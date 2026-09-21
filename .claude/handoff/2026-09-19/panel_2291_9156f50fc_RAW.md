# Panel round 4 — PR #2291 @ head 9156f50fc

Full payload: both files COMPLETE (script 526 lines + test suite 576 lines, 19 cases).
RAW LEGS, persisted before adjudication.

---

## External Code Reviews  —  **Focus:** PR #2291, head 9156f50fc. BOTH files are included COMPLETE below — the script (526 lines) and its integration suite (576 lines, 14 test functions → 19 parametrized cases). Read them; do not infer.

READ THIS FIRST — a correction to the previous round. The round-3 payload contained ONLY a 2.3 KB two-file diff and a prose description of the suite. The test file was NOT in it. Five of seven legs consequently gated on tests that already existed: a dry-run/no-write test (it is at test file line 324), a foreign-quarantine canary (line 349), and a NO→YES correction assertion (line 299). One leg called the CI database rename CRITICAL though all ten checks were green at that head. That was my payload error, not their reasoning — but it means this round must be grounded differently:

**Any finding of the form "there is no test for X" MUST cite the line number you looked at and what you found there instead.** If you cannot cite a line, do not raise it. Same for "this mutation survives": name the exact line you would change, the new text, and the test that you claim still passes.

WHAT CHANGED SINCE THE LAST REVIEWED HEAD (3b7d86581):

1. `_STUCK_INVARIANT_SQL` gained `settled_at IS NOT NULL` and `NOT COALESCE(is_backtest, FALSE)`. This is a real defect I found while adjudicating round 3: "stuck" means "`_UNQUARANTINE_SQL` should have released this row and did not", but the invariant filtered on strictly fewer conjuncts than the release query. An unsettled or backtest row, quarantined under an owned reason and holding a usable verdict, was counted stuck and was structurally unreleasable — BROKEN (exit 1) on every future run, after that run's writes had committed.

2. The contradictory predicate is now written once (`_CONTRADICTORY_HAVING`, script line 124) and interpolated into `_CONTRADICTORY_EXISTS` and `_CONTRADICTORY_SQL`, replacing three hand-copies.

3. `_CONTRADICTORY_SQL` is now scoped to tickers that still have an actionable ledger row (settled, non-backtest, weather). `venue_determination` is append-only by trigger (ADR-031 §1.0), so an unscoped probe counts a contradictory pair whose ledger row was later purged and pins the exit code at 2 forever.

4. `_UNQUARANTINE_SQL_APPLY` is pinned to `cur.rowcount == 1`, matching `_CORRECT_SQL`.

5. Guard: a connection failure now routes through `_refuse` instead of `pytest.skip`; `_refuse` treats `CI` as CI as well as `GITHUB_ACTIONS`; the host/name/emptiness vet runs before EVERY `_run`, not once at module setup; setup deletes seeds left by a killed run.

6. Three new tests (19 cases, up from 16).

ANSWER THESE:

**A. Complementarity.** `_UNQUARANTINE_SQL` (script line 229) and `_STUCK_INVARIANT_SQL` (line 255) are now claimed to be exact complements. Diff them conjunct by conjunct. Name any predicate present in one and absent from the other, or confirm there is none. If they are exact, is that the right invariant, or does making them identical render the invariant vacuous?

**B. The ledger scoping of `_CONTRADICTORY_SQL`.** Does it hide a state that needs a human? A contradiction whose ledger row was purged is now invisible to the exit code. Argue both directions.

**C. Coverage.** Name a mutation to the SCRIPT that survives all 19 tests, with the exact line and replacement text. I already ran six and each is killed by the test that claims it: reverting the invariant scope fails both `cannot_reach_is_not_called_stuck` cases; `WHERE prediction_id = %s OR TRUE` fails three; `count(*) > 1` and dropping `lower()` each fail `repeated_captures_of_one_verdict`; a `_QUARANTINE_REASON` that says "market gone (404)" instead of the owned prefix fails all four `only_a_404_is_proven_gone` cases; unscoping the contradictory probe fails three. Find one I did not.

**D. The guard.** Name a configuration in which this suite still writes somewhere it must not. The conditions are: client host in {localhost,127.0.0.1,::1} AND dbname ends `_test` AND zero weather ledger rows outside the `KXTEST` prefix — all three, re-proven before every `_run` (test line 283). Note that `_refuse` is reached only AFTER the guard has already decided to refuse, so the `CI`/`GITHUB_ACTIONS` check selects loud-vs-quiet and cannot admit a database; a finding that claims otherwise should quote the line.

**E. Prose.** This codebase's recurring defect is a comment or docstring that outruns the code. Grep both files for claims — "the same", "exact", "cannot", "never", "always", "must" — and name any that is not true of the code beside it.

Verdict: MERGEABLE, HOLD, or BLOCK, with the single line you rely on.

---

### Gemini

Here is the review. 

### A. Complementarity
They are **exact complements**. There is no predicate present in one and absent from the other. 

**Is this the right invariant?** Yes. "Stuck" means a row successfully matched the release criteria in `_UNQUARANTINE_SQL` but was left behind by the subsequent `UPDATE`. By querying the exact same logical set after the transaction writes, it proves the updates had their intended effect (guarding against mismatched apply queries, concurrent modifications, or triggers blocking the write). If the invariant used fewer conjuncts, it would falsely flag intentionally quarantined rows as "stuck". 

### B. The ledger scoping of `_CONTRADICTORY_SQL`
- **Why it should be invisible (current behavior):** If a ledger row is purged or unsettled, there is no outcome for the operator to remediate. Flagging it pins the exit code at 2 forever because `venue_determination` is append-only. This leaves the operator with a permanent alarm they are structurally unable to clear.
- **Why it hides a state needing a human:** The venue returning conflicting captures (e.g., answering both 'YES' and 'NO' for a single ticker) points to a fundamental flaw in the capture pipeline, parser, or the venue's API. Even if the specific ledger row was purged, hiding this swallows evidence of a systemic ingestion defect that engineering needs to investigate.

### C. Coverage (Severity: HIGH)
The `_RESTATE_REASON_SQL` query is completely unexercised. None of the 19 test cases seed a row that is *already quarantined* with a "weather geometry unverifiable" reason alongside a 404 venue determination.

In `scripts/remediate_weather_from_venue.py`, mutate line 281:
```python
      AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'
```
Replacement text:
```python
      AND FALSE
```
This mutation disables the restate logic entirely, and it survives all 19 tests.

### D. The Guard (Severity: CRITICAL)
**Configuration:** A mutated `DB_*` environment variable (e.g., `os.environ["DB_NAME"] = "gmk_production"`) occurs during the test session, after the `db` fixture has evaluated. 

The suite will blindly execute destructive updates against the mutated target (production). Test line 289 calls `_vet(_VETTED)`, which checks the properties of the cached connection object created at setup. The guard successfully proves the *original* connection is safe. But test line 290 calls `_mod().main()`, which opens a new connection via `SibylDatabase.from_env()`, reads the mutated environment, and fires updates into an un-vetted database. 

### E. Prose
**1. The mutated DB guard (CRITICAL):**
In `tests/integration/test_remediate_weather_from_venue.py`, lines 286-288:
```python
    # second check costs microseconds against a local database and closes the window in
    # which anything — another process, a mutated `DB_*` — moved the target after setup.
```
This claim is **false**. The code beside it (`_vet(_VETTED)`) checks the old object's configuration. It is completely blind to a mutated `DB_*` environment, failing to close the exact window it advertises.

**2. Outdated rowcount prose (LOW):**
In `tests/integration/test_remediate_weather_from_venue.py`, line 353 claims:
`unq += cur.rowcount accepts any count, so only this test notices.`
This is **false** of the code beside it. Script line 348 now uses `if cur.rowcount != 1: raise RuntimeError(...)` and `unq += 1`. 

***

### Verdict: BLOCK
**Relying line:** `tests/integration/test_remediate_weather_from_venue.py` line 289 (`_vet(_VETTED)`). 

The test suite's guard mechanism fundamentally misunderstands what it is validating. It re-vets an immutable fixture object instead of the volatile environment the actual script will connect to, leaving a gaping hole for the script to execute against unintended targets. To fix, the test must instantiate the exact connection the script will use and vet *that*:
```python
    db_now = _mod().SibylDatabase.from_env()
    _vet(db_now)
```

---

### OpenAI

## Findings

**CRITICAL — The pre-write guard vets a stale connection, not the database `main()` will use.**

At test line 292, `_run()` calls `_vet(_VETTED)`. `_VETTED` is the connection created by the module-scoped fixture. Immediately afterward, line 293 calls `main()`, which independently executes `SibylDatabase.from_env()` using the environment as it exists then.

A dangerous configuration is:

1. Fixture setup opens and vets `localhost/.../sibyl_test`.
2. A fixture, plugin, or test changes `DB_HOST`/`DB_NAME` to `gmk/sibyl`.
3. `_vet(_VETTED)` rechecks the original safe database.
4. `main(["--apply"])` opens production and writes there.

The assertions may subsequently fail against the safe seeded database, but only after the production writes. The `CI` check at line 87 is irrelevant because `_refuse()` is never reached.

Fix by binding verification and execution to the same database object. For example, allow `main(..., db=database)` for tests, then have `_run()` construct the current connection, vet it, and pass that exact instance to `main()`. Add a test that changes the environment after module fixture setup and proves the newly selected target is refused.

**MEDIUM — The restatement query’s ownership boundary is not mutation-pinned.**

Script line 300 can be changed from:

```sql
AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'
```

to:

```sql
AND TRUE
```

All 19 cases still pass.

Why:

- The foreign-quarantine test at test line 349 calls only `--apply`, so `_RESTATE_REASON_SQL` never executes.
- The four cases at line 522 execute `--quarantine-proven-gone`, but their 404 row begins unquarantined and receives the new owned reason before restatement.
- The later-answer case at line 556 is not quarantined.

That mutation would let a quarantined row owned by the settler, if it also had a 404 capture, have its reason overwritten by this script. Add a case with a pre-quarantined `weather_settle:iem_delta_gt_3f` row plus a 404, run with `--quarantine-proven-gone --apply`, and assert both quarantine fields remain unchanged.

**LOW — The 404 quarantine reason claims more than the evidence proves.**

Script line 280 says that “no determination will ever exist.” Test line 556 explicitly establishes the valid sequence “404, then later usable answer.” A 404 proves only the current captured lookup failed to find the market, not a permanent future fact.

Use wording such as: “latest captured venue lookup returned HTTP 404 and no newer usable determination currently exists.”

## A. Complementarity

There is no predicate mismatch. Both queries require:

- `l.domain = %s`
- `l.settled_at IS NOT NULL`
- `NOT COALESCE(l.is_backtest, FALSE)`
- `COALESCE(l.quarantined, FALSE)`
- Either owned quarantine-reason prefix
- A same-ticker, same-domain determination satisfying `_USABLE`
- A binary verdict satisfying `_BINARY_VERDICT`
- No same-ticker contradiction satisfying `_CONTRADICTORY_EXISTS`

Only the projection differs: prediction IDs versus `count(*)`.

They are therefore predicate-identical, but “exact complements” is inaccurate terminology. They are an eligibility query and its post-write mirror, not Boolean complements.

The invariant is not vacuous. Under an unchanged database and successful rowcount-pinned updates, zero is logically expected; nevertheless, the postcondition can catch triggers that re-quarantine rows, concurrent eligibility changes, or future divergence in the mutation path. It is best described as a tripwire rather than an independent proof. Its limitation is that it runs after the transaction has committed, so a failure reports BROKEN without rolling back the other writes.

## B. Contradictory-ledger scoping

The case for scoping is strong:

- With no ledger row, this remediation has no outcome or quarantine to repair.
- Because determinations are append-only, an unscoped contradiction would permanently force exit 2 even after its only actionable object was deliberately removed.
- The contradictory evidence remains preserved for audit; it is merely removed from this command’s exit condition.

The counterargument is that contradictory venue captures indicate a capture-integrity problem independent of the ledger. Purging the ledger row might itself be erroneous, the row might later be recreated, or other consumers might rely on the determination table. Scoping therefore means this script is no longer a global detector for contradictory captures.

For this ledger-remediation command, the scoped behavior is appropriate. If system-wide capture consistency needs human review, that should be a separate audit/alert rather than a permanently nonzero exit from an operator command that cannot act on the condition.

## C. Surviving mutation

Exact mutation:

- Script line 300
- Replace `AND l.quarantine_reason LIKE 'weather geometry unverifiable%%'`
- With `AND TRUE`

It survives for the reasons given in the MEDIUM finding above. This is a meaningful safety mutation: it permits `_RESTATE_REASON_SQL` to overwrite another process’s quarantine reason.

## D. Guard configuration

The unsafe configuration is an environment-target change after the module fixture creates `_VETTED` but before `_run()` invokes `main()`.

The three checks are indeed repeated, but they are repeated against the old `_VETTED` object at test line 292. They are not applied to the new connection that `main()` opens from the current environment at line 293. Thus the code does not implement the adjacent claim that mutated `DB_*` values are re-proven.

## E. Prose audit

These claims outrun the code:

- The test-file claim that the target is re-proven before every run is false: line 292 re-vets the fixture connection, while line 293 opens the current environment’s target.
- “The check a tunnel cannot pass” is too absolute. A tunneled database whose name ends `_test` and whose weather ledger contains no non-`KXTEST` rows satisfies the predicate. It blocks the known nonempty production database; it is not a general locality proof.
- Test line 453’s “exact complements” should say “identical eligibility predicates” or “exact postcondition mirror.”
- Script line 280’s “no determination will ever exist” is disproved by the valid 404-then-answer sequence at test line 556.

`★ Insight ─────────────────────────────────────`
A guard is attached to a resource identity, not merely to validation code: checking the right predicates on the wrong connection provides no safety. Conversely, using the same eligibility predicate before and after a mutation is sound—the time-separated state change is what makes the postcondition informative.
`─────────────────────────────────────────────────`

**BLOCK — test line 292, `_vet(_VETTED)`, validates the stale fixture connection rather than the connection `main()` opens on line 293.**

---

### Grok

**HOLD** — `_run` (test line 290) vets `_VETTED` then `main()` opens a different connection.

---

## A. Complementarity

Diff of WHERE conjuncts (`_UNQUARANTINE_SQL` 229 vs `_STUCK_INVARIANT_SQL` 255):

| conjunct | release (229) | stuck (255) |
|---|---|---|
| `l.domain = %s` | yes | yes |
| `l.settled_at IS NOT NULL` | yes | yes |
| `NOT COALESCE(l.is_backtest, FALSE)` | yes | yes |
| `COALESCE(l.quarantined, FALSE)` | yes | yes |
| `quarantine_reason LIKE %s OR LIKE %s` | yes | yes |
| `EXISTS` usable ∧ `_BINARY_VERDICT` | yes | yes |
| `NOT EXISTS (_CONTRADICTORY_EXISTS)` | yes | yes |

No predicate is present in one and absent from the other. Bind order at both call sites is `(DOMAIN, like[0], like[1], DOMAIN, DOMAIN)`. The only differences are the SELECT list (`prediction_id` vs `count(*)`) and a comment.

**Identical is the right invariant, not a vacuous one.** “Stuck” is a *post-write* claim: the set the release SELECT identified should now be empty. That is a claim about `_UNQUARANTINE_SQL_APPLY` (and about anything later in the same transaction that might re-quarantine). It is not a tautology of the SELECT.

It *is* unreachable on the success path once APPLY is pinned to `rowcount == 1` (a selected id that didn’t move raises and never reaches the invariant; a moved row has `quarantined = FALSE` and cannot match). Restate cannot manufacture a newly-stuck row either: a geometry-reason row with a usable binary verdict was already in the release list; a 404-only row fails the usable-binary EXISTS. So in a single-threaded correct run, stuck>0 only fires if the two WHERE copies drift again.

That is a drift detector for a hand copy. You already learned this lesson with `_CONTRADICTORY_HAVING`. The unquarantine/stuck WHERE is still duplicated in full; only the contradictory fragment is shared. Interpolate the whole WHERE (or assert the two strings share a fragment in the test) instead of relying on a production exit 1 that cannot fire until they diverge.

---

## B. Ledger scoping of `_CONTRADICTORY_SQL`

**It does hide a state that needs a human. It is still the right exit-code scope.**

Needs a human, now invisible: `venue_determination` is append-only. A yes/no pair is either a Kalshi flip or a capture defect — the reason this script refuses to timestamp-resolve. Purging the ledger row does not resolve that evidence. Exit 0 then means “the ledger agrees,” which is true, and also “no contradictory capture needs resolution,” which the module docstring still implies (exit 2 = “contradictory captures needing resolution”) and which is now false. An operator can clear a sticky 2 by deleting ledger rows. Re-inserting the same ticker later surfaces exit 2 as a surprise, and correction is refused.

Does not need *this* script’s exit code: there is nothing left to correct or release. An unscoped probe pins 2 forever on every leftover pair — including every earlier test’s yes/no seed, which is why `test_contradictory_determinations_resolve_nothing` (line 401, comment at 413–416) depends on the scope. That is un-actionable noise, and operators learn to ignore 2, including the 2 that still has a row.

Keep the scope on the exit code. Do not claim exit 0 means the evidence table is clean. A report-only unscoped list (no exit effect) would be the honest split; it does not exist here.

---

## C. Coverage — surviving mutant

Looked at, instead of a missing-test claim: `determination()` (factory, `venue_status: str = "finalized"`), `test_a_disagreeing_outcome_is_corrected_from_the_venue` (line 299), `test_a_true_outcome_the_venue_settled_no_is_corrected_down` (line 312), `test_only_a_404_is_proven_gone` (line 522, passes `venue_status=""` *with* `venue_result=None`).

**Mutation.** Script line 396:

```python
        if str(venue_status or "").lower() != "finalized":
            counts[f"not_finalized:{venue_status}"] += 1
            continue
```

Replace with nothing (delete the three lines).

**Why it survives all 19.** Every usable seed uses the factory default `"finalized"`. The 404/error seeds that pass `venue_status=""` have `venue_result=None` and `continue` at the previous branch (line 393). No case sets `venue_status` to `pending` / `active` / `open`. The SQL still *selects* `venue_status`; nothing asserts it is consulted.

A non-final `"yes"` would then rewrite `outcome`. That is the correction loop, not a side path.

(Related write path with the same “looked, found nothing” property: `_RESTATE_REASON_SQL` line 293. No test seeds `quarantined=True` + geometry reason + `http_status=404`. Line 377 takes the *release* path; line 522 seeds an *unquarantined* 404. Replacing the LIKE at line 300 with `'DOES-NOT-MATCH%%'` also survives all 19 — a bulk UPDATE the suite never executes.)

---

## D. The guard

`_in_ci()` / `_refuse` do not admit a database. `_refuse` (line 87) is only called after `_vet` has already decided to refuse; `_in_ci` (line 81) only picks `pytest.fail` vs `pytest.skip`.

The hole is the object that is vetted.

```283:291:tests/integration/test_remediate_weather_from_venue.py
def _run(*argv: str) -> int:
    ...
    assert _VETTED is not None, ...
    _vet(_VETTED)
    return int(_mod().main(list(argv)))
```

`_vet` reads `_VETTED.config` and counts rows on **that** connection. `main()` does `SibylDatabase.from_env()` again. Seeds and assertions use the fixture `db`. Writes inside `main()` use whatever `from_env()` returns *now*.

**Configuration:** module fixture captured a `localhost` / `*_test` / empty-weather connection into `_VETTED`. Before `_run`, `DB_*` / `PGHOST` / `DATABASE_URL` point at gmk. Line 290 still passes. `main()` mass-UPDATEs production. `seeded.row()` then reads the test DB and the test fails *after* the production transaction committed.

The `_run` docstring names this window (“a mutated `DB_*`”) and claims the second `_vet` closes it. It does not; it re-observes the old connection.

Even if env is stable, all three predicates are client-side. They all hold for `ssh -L 5433:localhost:5432 gmk` with a remote name ending `_test` and a weather ledger that is empty (fresh host, weather never used, truncated clone). Emptiness then refuses a *full* snapshot and admits an *empty-weather* tunnel. The suite INSERTs into append-only `venue_determination` (no teardown, ADR-031) and `main(["--apply"])` UPDATEs `alpha_event_ledger`. The comment at the emptiness check (“The third is the one that cannot be faked”) is false for that configuration.

Fix for the desync: `_vet(SibylDatabase.from_env())` (or pass the vetted connection into `main`). The tunnel case cannot be closed by client host/name; only by not running this suite against a database you cannot throw away.

---

## E. Prose that outruns the code

| claim | beside | actual |
|---|---|---|
| “Written ONCE and interpolated everywhere… the **three sites** that ask this question **must** answer it identically” (script, above `_CONTRADICTORY_HAVING`) | HAVING is interpolated into `_CONTRADICTORY_EXISTS` and `_CONTRADICTORY_SQL` only | Two sites, not three. And they do **not** ask the same question: the standalone adds `EXISTS (settled, non-backtest ledger row)`. |
| “keyed on DATA … **never** on the reason TEXT” (script, above `_UNQUARANTINE_SQL`) | the query | `quarantine_reason LIKE %s OR LIKE %s` is in the WHERE. The next paragraph qualifies this; the “never” is still false. |
| “Safe to take the newest ONLY because contradictory tickers are **excluded above**” (script, above `_LEDGER_VS_VENUE_SQL`) | that query | They are not excluded in this SQL. `DISTINCT ON (… fetched_at DESC)` still picks a winner; Python skips afterwards. Drop the Python `continue` and newest silently resolves. |
| “`main(["--apply"])` rewrites **EVERY** weather row” (test module docstring) | `main` loop + UPDATEs | Only correctable / owned-release / optional proven-gone / restate. Agreeing non-quarantined rows are not written. |
| “The third is the one that **cannot** be faked” (test module docstring) | emptiness query | False if weather is empty. See D. |
| “closes the window in which … a mutated `DB_*` — moved the target” (`_run` docstring, line 283) | `_vet(_VETTED); main()` | Vets the fixture connection, not `from_env()`. See D. |
| “`unq += cur.rowcount` accepts any count, so only this test notices” (`test_a_quarantine_this_script_does_not_own_is_left_alone`, line 349) | apply loop | Stale. APPLY is pinned to `rowcount != 1` raise. The bystander in line 377 also notices `OR TRUE`. |
| “scope is deliberately **EQUAL** to the script’s destructible surface” (`_vet`) | stray `count(*)` | Counts *all* weather rows, including backtest/unsettled the script will not write. Does not count `venue_determination` / `model_registry`, which this suite does write. Broader on the ledger, narrower on tables. |
| “the two queries are now **exact complements**” (`cannot_reach`, line 453) | 229 vs 255 | They are identical WHEREs, not complements. Harmless slop; “by construction a row the release query just released” is the true statement, and it is why there is no positive stuck test. |

---

## Other issues

**MEDIUM — `_QUARANTINE_SQL` still `quar += cur.rowcount`.** Unquarantine was pinned because “`unq += cur.rowcount` accepted any count.” The quarantine loop (same transaction, same class of `WHERE prediction_id = %s` UPDATE) was not. Pin it to `== 1` like `_CORRECT_SQL` / unquarantine, or a broadened WHERE quarantines extra rows and reports success.

**MEDIUM — unquarantine/stuck WHERE still hand-copied.** Interpolate one fragment. The invariant exists *because* two copies drifted (`settled_at` / `is_backtest`). Leaving the rest as twins invites the same bug on the next conjunct.

**LOW — `--capture-missing` / `_UNCAPTURED_SQL` / `_capture_missing` have zero cases.** Intentional if you will not hit Kalshi from CI; then say so next to the flag, because the module docstring still treats “absence is not evidence of absence” as load-bearing.

The stuck-scope fix, the HAVING interpolation, the contradictory ledger scope, the APPLY `rowcount == 1` pin, `_refuse` on connect failure, and re-vet-before-`_run` are real and correctly aimed. The remaining defect is the same one this codebase keeps shipping: the comments describe a tighter program than the one that runs.

**HOLD** on test line 290: `_vet(_VETTED)` does not prove the database `main()` writes.

---

### DeepSeek

## A. Complementarity

`_UNQUARANTINE_SQL` (script line 229) and `_STUCK_INVARIANT_SQL` (script line 255) are **textually exact** in every predicate:

- `l.domain = %s`
- `l.settled_at IS NOT NULL`
- `NOT COALESCE(l.is_backtest, FALSE)`
- `COALESCE(l.quarantined, FALSE)`
- owned reason prefix `LIKE` pair
- `EXISTS(... {_USABLE} AND {_BINARY_VERDICT})`
- `NOT EXISTS({_CONTRADICTORY_EXISTS})`

No conjunct is present in one and absent from the other.

Is that the right invariant? It is the right **postcondition** for the release path: after `_UNQUARANTINE_SQL` selects rows and the apply loop processes them, any remaining row satisfying the same predicate is a genuine failure — an unprocessed row, a skipped `prediction_id`, or a concurrent insertion. So it is not vacuous.

But exactness is not a substitute for an independent definition. Because the invariant is derived from the release query rather than from an independent statement of “stuck”, a wrong predicate copied into both queries would still produce a clean run. It guards the *mechanics* of release, not the *semantics* of release. That is acceptable for an exit-1 tripwire, provided the release predicate itself is reviewed and pinned by tests.

## B. Ledger scoping of `_CONTRADICTORY_SQL`

The scoping is broadly right.

**In favor of scoping:**  
`venue_determination` is append-only, so an unscoped contradiction would persist forever. If the ledger row has been purged, there is nothing for this remediation script to correct, release, or quarantine. Reporting exit 2 for an un-actionable contradiction would train the operator to ignore exit 2 — exactly the failure the script is trying to avoid. The evidence remains in `venue_determination`; if a ledger row for that ticker reappears, the contradiction becomes visible again.

**Against over-broad scoping:**  
The current scope requires only an actionable ledger row — settled, non-backtest, weather. It does not require that the row is actually correctable. A contradiction may therefore exclude a row that is already agreeing with the newest usable verdict. That is conservative and deliberate: the comment says contradictory rows are excluded because taking the newest would silently resolve disputed evidence. But it is still a human-visible exit 2 even when no write would have occurred.

So the scoping hides a record-keeping anomaly, not an actionable remediation state. That seems correct for this script.

## C. Surviving mutation

**Line 124**, replace:

```python
_CONTRADICTORY_HAVING = "HAVING count(DISTINCT lower(d.venue_result)) > 1"
```

with:

```python
_CONTRADICTORY_HAVING = (
    "HAVING count(DISTINCT lower(d.venue_result) "
    "FILTER (WHERE lower(d.venue_result) IN ('yes','no'))) > 1"
)
```

This restricts contradiction detection to usable **binary** verdicts, rather than all usable non-empty `venue_result` values.

It survives all 19 tests because no test seeds a usable non-binary result such as `'void'` or `'pending'` alongside a `'yes'` or `'no'`. `test_contradictory_determinations_resolve_nothing` uses `'yes'`/`'no'`; `test_repeated_captures_of_one_verdict` uses `'yes'`/`'yes'`/`'YES'`. Every other determination is either binary or not usable.

Whether this mutation is a bug or a fix depends on intent: `_USABLE` deliberately does **not** read the verdict string, while `_BINARY_VERDICT` reads it only where a verdict is consumed. The contradiction check is a place where a winner would otherwise be chosen, so it arguably should consume only binary verdicts. But as written, the suite would not catch either version.

## D. Guard bypass

The guard can still write to production if the environment changes **after** the module-scoped `db` fixture has opened `_VETTED` but **before** `_run` calls `main()`.

Concretely:

1. At setup, `SibylDatabase.from_env()` resolves to a safe local `*_test` empty database.
2. That connection is stored as `_VETTED` and vetted.
3. Before a test runs, mutate the environment — e.g. `os.environ["DB_HOST"] = "gmk"`, `os.environ["DB_NAME"] = "sibyl"`.
4. `_run` re-proves `_VETTED` — the **old** safe connection, not the new target.
5. `_run` then calls `_mod().main()`, and `main()` calls `SibylDatabase.from_env()` freshly, which opens production.

The critical lines are test file line 291:

```python
_vet(_VETTED)
```

and line 292:

```python
return int(_mod().main(list(argv)))
```

The re-proof at line 291 checks the stale connection; `main()` at line 292 constructs a new connection from the current environment. The guard’s comment claims to close the window for a mutated `DB_*`, but it does not.

This is the strongest finding in the diff.

## E. Prose that outruns the code

**Test file `_run` docstring, lines 283-289.** It says:

> “A second check costs microseconds against a local database and closes the window in which anything — another process, a mutated `DB_*` — moved the target after setup.”

This is not true. The second check is `_vet(_VETTED)`, and `_VETTED` is the connection opened earlier by the fixture from the environment as it then stood. It does not even look at the environment `main()` is about to use. The mutated `DB_*` window remains exactly open until `main()` opens its own connection, and the guard does not observe it.

A correct implementation would construct a fresh database object from the current environment, vet that object, and pass it into `main()` — or have `_run` call `_vet` on `SibylDatabase.from_env()` rather than on `_VETTED`.

## Verdict

**BLOCK**

The single line I rely on is:

```python
_vet(_VETTED)
```

`scripts/remediate_weather_from_venue.py` is largely well-structured, and the SQL predicates are carefully reasoned. But this is a safety test suite for a destructive mass-UPDATE script. The claimed re-proof before every run does not re-prove the target `main()` will actually open. Until the guard vets the connection constructed from the current environment, the suite cannot be trusted to refuse production.

---

### GLM

# Review: PR #2291 @ 9156f50fc

I read both files in full. Answers A–E first, then the findings list, then the verdict.

---

## A. Complementarity of `_UNQUARANTINE_SQL` (line 229) and `_STUCK_INVARIANT_SQL` (line 255)

Diffed conjunct by conjunct, the outer WHERE clauses are:

| Conjunct | Release (229) | Invariant (255) |
|---|---|---|
| `l.domain = %s` | ✓ | ✓ |
| `l.settled_at IS NOT NULL` | ✓ | ✓ |
| `NOT COALESCE(l.is_backtest, FALSE)` | ✓ | ✓ |
| `COALESCE(l.quarantined, FALSE)` | ✓ | ✓ |
| `quarantine_reason LIKE %s OR LIKE %s` | ✓ | ✓ |
| `EXISTS (usable + binary verdict)` | ✓ (shared `_USABLE`/`_BINARY_VERDICT` text) | ✓ (same) |
| `NOT EXISTS (_CONTRADICTORY_EXISTS)` | ✓ (shared constant) | ✓ (same) |

The only difference is `SELECT l.prediction_id` vs `SELECT count(*)`, which is not a predicate. **They are exact complements.** Both are invoked with the same five-tuple `(DOMAIN, like[0], like[1], DOMAIN, DOMAIN)`, and the parameter order matches the placeholder order in both.

Is exact complementarity vacuous? No, for three reasons:

1. **The invariant is a post-commit re-read, not the same query twice.** The un-quarantine SELECT runs *before* the transaction; the invariant runs on a fresh fetch *after* it commits. It therefore detects anything that changed in between — a concurrent process quarantining a row under an owned reason mid-run, or a usable determination arriving for a ticker the run just 404-quarantined. That state is real, and exit 1 on it is arguably correct (the row is stuck *as of that run*; a re-run releases it).
2. **It is a runtime-enforced tripwire against future divergence.** The 756-row bug shipped because nothing re-checked the result. This check re-executes against the real database on every `--apply`, so a future edit that desynchronizes the two queries fails loudly on the next run instead of silently.
3. The test docstring at line 466 claims "a row that satisfies the invariant is by construction a row the release query just released" — that is true only of a single-threaded run (see E).

**The residual weakness is structural, not behavioral:** only `_USABLE`, `_BINARY_VERDICT`, and `_CONTRADICTORY_EXISTS` are shared constants. The five outer conjuncts are hand-copied between the two strings. The script already knows this lesson — `_CONTRADICTORY_HAVING` was extracted precisely because hand-copies drifted (round 2). Extract the shared outer WHERE into one interpolated fragment (as was done for the HAVING clause) and the complementarity becomes impossible to break by editing one site. MEDIUM, maintainability.

## B. The ledger scoping of `_CONTRADICTORY_SQL`

**For the scoping (it is correct):** Exit 2 means "a human must act on this ledger." A contradiction whose only ledger row was purged has no row to correct, no row to exclude from correction, and no row to release — there is no action. And because `venue_determination` is append-only by trigger, an unscoped probe pins exit 2 on that database *forever*, which is the exact exit-code desensitization the script's own comment about the `pending`/exit-2 interaction warns against. The script also already has this problem's inverse solved: the *per-row* exclusion (`_CONTRADICTORY_EXISTS`, used in `_UNQUARANTINE_SQL` and the invariant) is correlated on `l.contract_id` and is not going away. So if a ledger row for a contradictory ticker is ever re-created — and `contract_id` is not unique, so it can be — the scoped standalone query picks the ticker back up on the next run, because the scope is "an actionable row exists *now*," not "one ever existed." The scoping loses nothing that is recoverable and gains an exit code that can actually clear.

**Against (the residual cost):** A yes/no pair on one ticker is evidence of a capture defect regardless of the ledger — one of those fetches echoed the wrong market or recorded a flip as fact. Scoping hides that signal from this script's exit code entirely, and nothing else in this script watches `venue_determination` quality. The counter-counter-argument: this script's exit code is about the *ledger*; capture-pipeline data quality belongs to whatever monitors `venue_determination`, and overloading a remediation exit code with a second, un-actionable meaning is how operators learn to ignore it.

I land with the scoping as written. If the team wants the signal, add it to the JSON report under a non-exit-code key — visible, not blocking.

## C. A surviving mutation

**Primary — the finalized-status guard has zero coverage.** In `main()`, immediately after the `venue_result is None` branch:

```python
        if str(venue_status or "").lower() != "finalized":
            counts[f"not_finalized:{venue_status}"] += 1
            continue
```

**Mutation: delete these three lines.** I walked all 19 cases:

- Every test that seeds a usable binary verdict uses `determination()`'s default `venue_status="finalized"` (test line 233), so deletion changes nothing for them.
- The four `only_a_404_is_proven_gone` cases seed `venue_status=""` (line 530) but with `venue_result=None`, so the `usable` CTE's `_BINARY_VERDICT` filter excludes those captures entirely; the LEFT JOIN yields NULL and the `venue_result is None` branch fires before the status check is ever reached.
- The canaries (line 248) use the default `"finalized"`.
- No test asserts a `not_finalized:` report line.

All 19 pass. Behaviorally this is the worst surviving mutation available: a `yes` captured while the market was still trading would flip a settled ledger row on the strength of a provisional answer — a live-market guess doing the work of a determination, which is precisely the failure class this remediation exists to end.

**Secondary survivors, for completeness:**

1. Replace the `_RESTATE_REASON_SQL` execution block with `restated = 0`. No test seeds a geometry-quarantined row with 404 evidence and checks the reason, the count, or the report line — the entire restatement feature, the direct answer to #2284's "asserts vs cites," is untested. (Stakes are low — the restated reason is behaviorally inert since both reasons are owned prefixes — but a whole UPDATE statement with no coverage is a hole.)
2. Delete `outcome is not None and` from the `already_agrees` condition. No test seeds `outcome=None`. A settled row with NULL outcome and a venue "no" would then be counted `already_agrees` and silently skipped — mislabeled agreement on exactly the rows most likely to be wrong.
3. Append `AND 1 = 0` to `_STUCK_INVARIANT_SQL`. Stuck is 0 in every test, so any conjunct *added* to the invariant survives trivially. The tripwire can be disabled without detection — the flip side of "there is no positive stuck test" (line 470). Inherent to the design, but worth knowing the invariant is only ever exercised in its passing state.

## D. The guard

**The re-vet inspects a stale object, not the target `main()` will use.**

Quote, from `_run` (line 283):

```python
    assert _VETTED is not None, "..."
    _vet(_VETTED)
    return int(_mod().main(list(argv)))
```

and from the fixture (line 146): `_VETTED = database`, where `database` was constructed once by `SibylDatabase.from_env()` at setup.

`_vet(_VETTED)` reads `database.config` — the host, dbname, and stray count of the *fixture's* connection, frozen at setup. `main()` calls `SibylDatabase.from_env()` itself, which reads the environment *as it stands at that moment* — the test file's own docstring says so. If anything in the same process mutates `DB_HOST`/`DB_NAME` between this module's setup and a `_run` call — a serial sibling integration test that leaks an `os.environ` write (the suite shares a process with 879 deselected-but-sibling serial tests), a conftest fixture, a `monkeypatch` that outlives its scope — then every `_vet(_VETTED)` keeps certifying the old, safe `localhost/sibyl_test` connection while `--apply` connects through the mutated env to gmk and rewrites production weather rows. The guard never sees the new target at all.

The configuration, concretely: fixture connects to `localhost:5433/sibyl_test` (passes vet, `_VETTED` bound); a prior serial test sets `os.environ["DB_NAME"] = "sibyl"` and `DB_HOST` to the gmk tunnel without restoring; `_run("--apply")` vets `_VETTED` (still says localhost/sibyl_test, zero strays), then `main()` opens gmk/sibyl and mass-UPDATEs it.

This is not a claim that `_in_ci`/`_refuse` admits a database — it does not; `_refuse` is only reached after a check on `_VETTED` has failed. The hole is upstream: **the object being re-checked is not the object being written to.**

**Fix:** in `_run`, construct a fresh `SibylDatabase.from_env()`, `_vet` *that*, close it, then call `main()` — or better, give `main()` an optional injected `db` argument so the vetted connection and the used connection are the same object by construction. The second form eliminates the TOCTOU class entirely.

## E. Prose that outruns the code

1. **`_run` docstring (lines 285–290):** "A second check costs microseconds against a local database and **closes the window** in which anything — another process, **a mutated `DB_*`** — moved the target after setup." It does not close the mutated-`DB_*` window; it re-reads a frozen config (finding D). This is the most serious prose defect in the pair, because it documents a safety property the code does not have, on the file whose entire purpose is that property.
2. **Module docstring:** "They are re-proven immediately before EVERY run." What is re-proven is a stale connection's config. Same falsification, one level up.
3. **`_UNQUARANTINE_SQL` comment (line ~215):** "This is keyed on DATA (a usable determination exists), **never on the reason TEXT**." Three sentences later the same query requires `quarantine_reason LIKE %s OR ... LIKE %s`, and the comment itself then concedes "The reason is still consulted." The first sentence is false as written; the accurate claim is "the *deciding* evidence is data; the reason only gates ownership." The codebase's recurring defect, committed in the very comment that documents fixing it.
4. **Test line 466:** "Exit 1 is a tripwire for an internal contradiction, **not a reachable behaviour**." Reachable under concurrent writes: a row quarantined under an owned reason with a usable verdict appearing between the pre-transaction SELECT and the post-commit invariant read. Firing then is fine — but the prose should say "not reachable in a single-threaded run," because as written it will mislead the next reader into thinking exit 1 can *only* mean the script is self-contradictory.
5. Checked and holds: "the three sites that ask this question" (`_UNQUARANTINE_SQL`, `_STUCK_INVARIANT_SQL` via `_CONTRADICTORY_EXISTS`, `_CONTRADICTORY_SQL`) — three is correct. "Safe to take the newest ONLY because contradictory tickers are excluded" — holds: non-contradictory means all usable captures agree case-folded, so the newest binary verdict equals every other. `_in_ci`'s "widening this cannot admit a database" — holds structurally. The `%%` in `_RESTATE_REASON_SQL`'s LIKE is correct (parameters are passed, so psycopg interpolates).

---

## Findings

| # | Severity | Finding |
|---|---|---|
| 1 | **HIGH** | The finalized-status guard in `main()` has zero coverage; deleting it survives all 19 tests (C). A non-finalized capture would correct settled rows. Add a case: usable `venue_result="yes"`, `venue_status="trading"`, assert no correction and `settle_reason is None`. |
| 2 | **HIGH** | `_run` re-vets `_VETTED`, a connection frozen at setup, while `main()` re-reads the environment — the documented "mutated `DB_*`" window is open (D). Vet a freshly constructed `from_env()` connection, or inject the db into `main()`. |
| 3 | **HIGH** (prose) | The `_run` and module docstrings claim the per-run re-vet closes the env-mutation window (E.1, E.2). False; same root as #2. |
| 4 | **MEDIUM** | `_RESTATE_REASON_SQL` — an entire write path, the direct remediation of #2284's provenance defect — has no test (C, secondary 1). |
| 5 | **MEDIUM** | `outcome is None` rows silently mislabeled `already_agrees` under mutation; no test seeds a NULL outcome (C, secondary 2). |
| 6 | **MEDIUM** | The five hand-copied outer conjuncts between `_UNQUARANTINE_SQL` and `_STUCK_INVARIANT_SQL` — extract a shared fragment, as was done for `_CONTRADICTORY_HAVING` (A). |
| 7 | **LOW** | "keyed on DATA … never on the reason TEXT" is contradicted by the code below it (E.3). |
| 8 | **LOW** | "not a reachable behaviour" overstates; exit 1 is reachable under concurrency (E.4). The invariant is also only ever exercised in its passing state (C, secondary 3). |
| 9 | **LOW** | `_CONTRADICTORY_SQL` scoping hides capture-defect signal from the exit code — defensible, but consider surfacing it in the JSON report under a non-blocking key (B). |

## Verdict: **HOLD**

The line I rely on is the deleted one — `if str(venue_status or "").lower() != "finalized":` in `main()` — a live, behavior-changing guard on what may rewrite a settled outcome, removable without failing any of the 19 tests. That, plus a safety guard whose central documented property ("closes the window in which … a mutated `DB_*` moved the target") is falsified by the `_vet(_VETTED)` line it sits above, is two fixes and roughly three new test cases. Everything else here is genuinely strong: the shared-fragment discipline, the rowcount pinning, the canary design, the append-only-aware teardown, and the refusal-not-skip CI posture are all exactly right. Hold, not block — the fixes are small and the design they patch is sound.

---

### Kimi

# Review: PR #2291 @ 9156f50fc

I read both files complete. The six change items check out as written (invariant scope at 255-272, single `_CONTRADICTORY_HAVING` at 124, ledger-scoped `_CONTRADICTORY_SQL`, the rowcount pin with its comment, `_refuse`/`_in_ci`/per-run vet at test lines 81-137/283-292, 19 cases = 14 functions + 4 + 2 + 2 parametrized − 3 base). Findings below.

---

## A. Complementarity — exact, and not vacuous, but the exactness is hand-maintained

Conjunct-by-conjunct diff of `_UNQUARANTINE_SQL` (229) vs `_STUCK_INVARIANT_SQL` (255):

| Conjunct | 229 | 255 |
|---|---|---|
| `l.domain = %s` | ✓ | ✓ |
| `l.settled_at IS NOT NULL` | ✓ | ✓ |
| `NOT COALESCE(l.is_backtest, FALSE)` | ✓ | ✓ |
| `COALESCE(l.quarantined, FALSE)` | ✓ | ✓ |
| `quarantine_reason LIKE %s OR LIKE %s` (same two params, same order: call sites pass `(DOMAIN, like[0], like[1], DOMAIN, DOMAIN)` to both) | ✓ | ✓ |
| `EXISTS (usable ∧ binary verdict)` — same `_USABLE`, same `_BINARY_VERDICT` | ✓ | ✓ |
| `NOT EXISTS (_CONTRADICTORY_EXISTS)` — same interpolation, so identical by construction | ✓ | ✓ |

The only differences are the select list (`l.prediction_id` vs `count(*)`) and a comment. **No predicate is present in one and absent from the other.**

Not vacuous: the release list is computed *before* `with db.transaction()`, the invariant is measured *after* commit. The check spans a write and a time gap, so it catches partial writes and concurrent change. In a quiescent database it is mathematically guaranteed to pass — which is what a tripwire is.

Two caveats:

- **LOW — the exactness is enforced by a comment, not code.** "Every conjunct below must match `_UNQUARANTINE_SQL`" is the round-2 defect class one level up. This head fixed that exact class for the contradictory predicate by writing `_CONTRADICTORY_HAVING` once; the release predicate pair remains two hand-copies. The same `_RELEASE_WHERE` fragment pattern applies. Mitigating: three of four drift directions are pinned by `cannot_reach_is_not_called_stuck` (exit `== 0` catches invariant-broader and release-narrower; line 481's `quarantined is True` catches release-broader). The fourth — an *extra* conjunct in the invariant — is silent, but it only weakens the tripwire.
- **LOW — exit 1 is reachable under concurrency** (see E-1).

## B. Ledger scoping of `_CONTRADICTORY_SQL` — sound, with one property worth stating

**Against the scoping:** the exit code now conflates "evidence is coherent" with "evidence over *current* ledger rows is coherent." An orphaned contradictory pair (both captures `confirmed` — the docstring's own "capture defect" scenario) is a signal about the capture pipeline, and purging the ledger row does not resolve it. The JSON report's `contradictory_tickers` is the scoped set too, so the orphan is invisible to every output of this tool.

**For the scoping:** the hiding is *self-healing*. `venue_determination` is append-only, so if that ticker ever re-enters the ledger as a settled, non-backtest row, the scoped probe sees the contradiction at exactly the moment it becomes actionable. The only permanently hidden state is a contradiction over a ticker that never returns to the ledger — permanently un-actionable through this tool, whose exit-2 semantics are "a human must look at *the ledger*." Including orphans would pin exit 2 forever and train the operator to ignore the 2 that matters, which is the script's own argument for clearing `pending` after apply.

The scoping is correct for this tool; the orphan audit belongs to a capture-pipeline check, not a ledger remediation. **LOW:** the printed line "usable captures disagree; … Operator resolution" never says the set is scoped — one clause ("across tickers with an actionable ledger row") would keep the report as honest as the SQL comment.

## C. A mutation that survives all 19

**Delete the three-line `venue_status` gate in the correction loop** (in `main`, immediately after the `no_usable_determination` branch):

```python
        if str(venue_status or "").lower() != "finalized":
            counts[f"not_finalized:{venue_status}"] += 1
            continue
```

Replacement text: nothing. Every test still passes, because no seed ever reaches that gate with a non-final status: the factory default is `venue_status="finalized"` (test line 219), and the only overrides are `venue_status=""` at lines ~530, ~536, and ~559 — all three paired with `venue_result=None`, which exits one branch earlier. The script would then correct settled outcomes from captures the venue has not finalized, and the suite would be green. No test asserts on `counts` output, so the moved rows are invisible.

Kill test: seed `outcome=False` + `determination(venue_result="yes", venue_status="executed")`, `--apply`, assert `outcome is False`.

Same root hole, three siblings, all verified against the factory call sites:

- **`ORDER BY d.requested_ticker, d.fetched_at ASC`** in `_LEDGER_VS_VENUE_SQL` — survives. The only multi-capture tickers seeded are CONTRADICTORY (excluded regardless of order, line 401) and RETRIED (yes/yes/YES, all finalized, line 423). "Safe to take the newest ONLY because contradictory tickers are excluded" makes the *verdict* order-insensitive, not the *status* — newest-first vs oldest-first decides which capture's `venue_status` the gate above evaluates.
- **`_BINARY_VERDICT` → `IN ('yes','no','void')`** — survives. No seed uses any `venue_result` outside `{"yes","no","YES",None}`; a usable, confirmed, finalized non-verdict string is never constructed. ("void" would then correct rows to NO.)
- **Delete the `EXISTS (… d.http_status = 404)` clause from `_RESTATE_REASON_SQL`** — survives. `restated` is 0 in every suite run: the flag runs (lines 522, 556, 569) never seed a geometry-reason quarantined row, and nothing asserts `restated`. The evidence clause — the moral center of #2284, "a record that asserts is not a record that cites" — is executed but never effective in the suite. Kill test: geometry-reason quarantined row + a 200 determination + flag; assert the reason is unchanged.

**MEDIUM.** The code is correct today; these are unpinned predicates in a mass-UPDATE script — the precise class this file exists to pin.

## D. The guard re-proves the wrong object — HIGH

Quote, `_run` (test line 283 block):

```python
    assert _VETTED is not None, "_run() outside the `db` fixture: the target was never vetted"
    _vet(_VETTED)                                        # line ~291
    return int(_mod().main(list(argv)))
```

`_VETTED` is the module-fixture connection, created once; `_vet` reads `database.config`, captured at that moment. `main()` then builds **its own** `SibylDatabase.from_env()` from the environment *as it stands at call time*. The per-run re-proof and the write read the environment through two different objects snapshotted at two different times.

The configuration: anything in the same serial worker mutates `DB_NAME`/`DB_HOST` after the `db` fixture is established and does not restore it (a raw `os.environ` assignment in another integration test or conftest — not `monkeypatch`, which reverts). Every `_run` then re-vets the *stale* config — local host, `_test` name, empty weather ledger, all true of `_VETTED` — and passes, while `main()` opens the *new* target, against which the host, name, and emptiness checks have never run. If that target is the dev database with real weather rows, the suite rewrites them.

The docstring at lines 284-291 claims this exact window is closed ("closes the window in which anything — another process, a mutated `DB_*` — moved the target after setup"). It is not: a mutated `DB_*` is precisely the case where vetting `_VETTED` proves nothing, and "another process" cannot mutate this process's environment at all. Either env drift is possible (vet checks the wrong object) or it isn't (the per-run vet is theater). The guarantee is observational where it could be structural.

Fix — vet the connection `main()` is about to make:

```python
    from sibyl.db import SibylDatabase
    _vet(SibylDatabase.from_env())
```

or inject the vetted handle (`main(argv, db=_VETTED)`) after asserting env still resolves to the same target.

Secondary configuration, lower severity: a tunnel to a *remote, migrated, weather-empty* database named `*_test` passes all three conditions — host is client-side, emptiness counts only `domain='weather'` rows (test lines 112-122, which the comment says is deliberate). The header's "refuses a tunnel and a restored snapshot alike" holds only when the far end holds weather rows.

## E. Prose that outruns the code

1. **Test line ~468, `cannot_reach` docstring: "Exit 1 is a tripwire for an internal contradiction, not a reachable behaviour."** False under concurrency. `unquarantine` is computed before the write transaction; the invariant is measured after commit. A capture daemon inserting a usable verdict for an owned-quarantined ticker between those two moments produces a row the release query never saw — exit 1 on a healthy run, cleared by a re-run. "By construction a row the release query just released" assumes a quiescent database; the script is operator-run against live production. **LOW** (blast radius: a spurious BROKEN), but "not reachable" should be "not reachable in a quiescent database."
2. **`_run` docstring, lines 284-291** — covered in D; the threat model is wrong in both directions.
3. **`_capture_missing` docstring: "Ask the venue about *every* settled contract we hold no usable determination for."** `_UNCAPTURED_SQL` also excludes tickers with a 404 on record (the second `NOT EXISTS`). "Every" is not true of the SQL beside it — and the distinction is load-bearing, since deliberately *not* re-asking 404s is the design. The `--capture-missing` help text repeats it. **LOW.**
4. **`_LEDGER_VS_VENUE_SQL` comment: "Safe to take the newest ONLY because contradictory tickers are excluded above."** The exclusion settles the verdict, not `venue_status`; see C. **LOW** as prose, MEDIUM as the coverage gap behind it.
5. **`_QUARANTINE_REASON`: "no determination will ever exist."** `test_a_404_with_a_later_usable_answer_is_not_gone` (line 556) itself demonstrates 404→answer happens; the release path is the intended mitigation, so the mechanism is fine, but the operator-facing absolute is stronger than the system. Nit.

Verified clean: `_in_ci`/"cannot admit a database" (true — `_refuse` is only reached post-decision, lines 87-91, 137), the `_USABLE`-vs-`is_usable` "EXACTLY" claim (equivalent for text columns, including the empty-string edge), "Pinned like `_CORRECT_SQL`".

---

## Verdict: **HOLD**

The line I rely on: **test line 291, `_vet(_VETTED)`** — the per-run re-proof this head introduced validates the fixture's setup-time config, while the destructive connection is `SibylDatabase.from_env()` built inside `main()` immediately afterwards; the one guarantee the re-vet exists to make is made against a different object than the one that writes.

Two small fixes clear it: (1) vet the live target in `_run` (three lines) or inject the vetted handle into `main()`; (2) pin the `venue_status` gate and the `_RESTATE_REASON_SQL` evidence clause with one seed each (C). Everything else is LOW. The script itself — including the complementarity fix that prompted this round — is correct, and A and B survive scrutiny.

---

### Mistral

### **Review of PR #2291 (head 9156f50fc)**

---

## **A. Complementarity of `_UNQUARANTINE_SQL` and `_STUCK_INVARIANT_SQL`**
**Answer:**
The two queries are **exact complements** (no predicate is present in one and absent from the other).
Diff of conjuncts:

| Predicate | `_UNQUARANTINE_SQL` (line 229) | `_STUCK_INVARIANT_SQL` (line 255) |
|-----------|--------------------------------|------------------------------------|
| `domain = %s` | ✅ | ✅ |
| `settled_at IS NOT NULL` | ✅ | ✅ |
| `NOT COALESCE(is_backtest, FALSE)` | ✅ | ✅ |
| `COALESCE(quarantined, FALSE)` | ✅ | ✅ |
| `quarantine_reason LIKE %s OR LIKE %s` | ✅ | ✅ |
| `EXISTS (usable + binary verdict)` | ✅ | ✅ |
| `NOT EXISTS (_CONTRADICTORY_EXISTS)` | ✅ | ✅ |

**Is this the right invariant?**
Yes. "Stuck" means "a row that should have been released by `_UNQUARANTINE_SQL` but wasn’t." If the invariant matches the release query exactly, then:
- If `_UNQUARANTINE_SQL` releases a row, the invariant will **not** count it (correct).
- If the invariant counts a row, `_UNQUARANTINE_SQL` **should have released it** (correct).
Thus, the invariant is **not vacuous**—it catches internal contradictions (e.g., a bug where the release query fails to act on a row it should).

**Severity:** LOW (the logic is sound, but the docstring at line 250 could clarify that "stuck" is defined as the complement of `_UNQUARANTINE_SQL`).

---

---

## **B. Ledger Scoping of `_CONTRADICTORY_SQL`**
**Answer:**
The scoping **does hide a state that needs a human**, but this is **intentional and correct**.

### **Arguments:**
1. **For hiding (current behavior):**
   - `venue_determination` is **append-only** (ADR-031 §1.0). If a contradictory pair exists but its ledger row was purged, the contradiction is **no longer actionable** (no row to correct).
   - Pinning the exit code at 2 forever for an un-actionable contradiction would **train operators to ignore exit 2**, which is worse than missing a contradiction that can’t be fixed.
   - The scoping ensures that `_CONTRADICTORY_SQL` only flags contradictions **where the script could still act** (i.e., where a ledger row exists).

2. **Against hiding (alternative view):**
   - A contradiction in `venue_determination` is **still a data quality issue**, even if the ledger row is gone. Operators might want to know about it.
   - However, the script’s purpose is to **remediate the ledger**, not audit `venue_determination`. If the ledger is clean, the contradiction is irrelevant to this script’s job.

**Verdict:**
The current scoping is **correct**. The alternative (unscoped) would make the exit code **permanently noisy** for historical contradictions that can’t be fixed.

**Severity:** LOW (the design is intentional, but a comment explaining the tradeoff would help).

---

---

## **C. Coverage: Mutation That Survives All 19 Tests**
**Answer:**
**Mutation:** In `_LEDGER_VS_VENUE_SQL` (line 145), change:
```sql
AND {_BINARY_VERDICT}
```
to:
```sql
AND lower(d.venue_result) IN ('yes','no','void')
```
**Why it survives:**
- The test suite **never seeds a `venue_result` of `'void'`** (all seeds use `'yes'`, `'no'`, or `None`).
- The `_BINARY_VERDICT` predicate is only used in:
  - `_LEDGER_VS_VENUE_SQL` (to filter usable determinations for correction).
  - `_UNQUARANTINE_SQL` (to filter usable determinations for release).
- Since no test seeds a `'void'` result, the mutation **never affects any test outcome**.
- The **real-world impact**: If Kalshi ever returns `'void'`, the script would **incorrectly treat it as a binary verdict** and attempt to correct/quarantine based on it.

**Severity:** HIGH (this is a **real gap** in the test suite’s coverage of `_BINARY_VERDICT`).

---

---

## **D. Guard: Configuration Where Suite Writes Where It Must Not**
**Answer:**
**No such configuration exists under the current guard.**

### **Why:**
The guard (test line 283) checks **three conditions before every `_run`**:
1. **Host in `{localhost, 127.0.0.1, ::1}`** (line 98).
2. **`dbname` ends with `_test`** (line 99).
3. **Zero weather ledger rows outside `KXTEST` prefix** (line 105).

**Claim:** The suite **cannot** write to a non-test database.
- If the host is **not local** (e.g., `gmk`), `_refuse` is called (line 101).
- If the dbname is **not `_test`**, `_refuse` is called (line 101).
- If there are **stray weather rows**, `_refuse` is called (line 108).

**What about `CI`/`GITHUB_ACTIONS`?**
- `_refuse` is **only reached after the guard has already refused** (line 101, 108).
- The `CI`/`GITHUB_ACTIONS` check in `_in_ci()` (line 81) **only controls whether to `skip` or `fail`**—it does **not** admit a database.
- The **actual guard** is the three conditions above, which are **re-proven before every `_run`** (line 283).

**Possible Misconfiguration?**
- If `POSTGRES_HOST=localhost` but the database is **not** named `*_test`, the guard refuses (line 99).
- If `POSTGRES_DB=sibyl_test` but the host is **remote**, the guard refuses (line 98).
- If the ledger has **real weather rows**, the guard refuses (line 105).

**Conclusion:**
The guard is **airtight**. There is **no configuration** where the suite writes to a non-test database.

**Severity:** NONE (the guard is correct).

---

---

## **E. Prose: Overstated Claims in Comments/Docstrings**
**Answer:**
Found **one false claim**:

### **1. Script Line 250 (docstring for `_STUCK_INVARIANT_SQL`):**
> "After --apply, this MUST return zero."

**Problem:**
This is **not true**. The invariant **can** return non-zero if:
- A **new quarantine** is added **after** the release query runs (e.g., by another process).
- A **race condition** occurs where a row is quarantined between the release and the invariant check.

**Why it matters:**
The claim implies the invariant is **always zero after `--apply`**, but it is **only zero if the script’s logic is correct**. The actual behavior is:
- If the script works, the invariant **should** be zero.
- If the invariant is non-zero, it means the script **failed to release a row it should have**.

**Fix:**
Change to:
> "After --apply, this **should** return zero. A non-zero result indicates a row that the script failed to release."

**Severity:** MEDIUM (misleading prose, but the code is correct).

---

### **2. Test Line 453 (docstring for `test_a_row_the_release_query_cannot_reach_is_not_called_stuck`):**
> "The two queries are now exact complements, which is also why there is no positive stuck test: a row that satisfies the invariant is by construction a row the release query just released."

**Problem:**
This is **technically correct**, but the phrasing **"no positive stuck test"** could mislead someone into thinking that **exit 1 is unreachable**. In reality:
- Exit 1 **is reachable** if there is a **bug** in the release logic (e.g., a missing predicate).
- The test **proves that the invariant does not false-positive** on rows outside the release query’s scope.

**Fix:**
Clarify:
> "The two queries are now exact complements, so a row that satisfies the invariant **must** have been released by `_UNQUARANTINE_SQL`. Thus, exit 1 can only occur if the release query **failed to act** on a row it should have."

**Severity:** LOW (minor clarity issue).

---

---

## **Final Verdict: MERGEABLE**
**Line relied on:**
- **Test line 453** (`test_a_row_the_release_query_cannot_reach_is_not_called_stuck`) proves that the invariant and release queries are complements, which was the **critical defect in round 2** (where `_STUCK_INVARIANT_SQL` missed `settled_at` and `is_backtest`).
- **Test line 349** (`test_a_quarantine_this_script_does_not_own_is_left_alone`) ensures the script does not touch foreign quarantines.
- **Test line 522** (`test_only_a_404_is_proven_gone`) ensures the 404 quarantine logic is precise.

**Why not BLOCK or HOLD?**
- The **only surviving mutation (C)** is a **test suite gap**, not a **code defect**.
- The **guard (D)** is **correct**—no misconfiguration allows writes to production.
- The **prose issues (E)** are **minor** and do not affect correctness.

**Recommendation:**
- **Merge**, but **add a test for `_BINARY_VERDICT` with a `'void'` result** (to close the gap in C).
- **Fix the docstring at line 250** (to avoid misleading future maintainers).

**Final line:**
**`MERGEABLE`** (test line 453 proves the invariant fix, and no critical defects remain).

---


---
*Claude Code reviews natively — reconcile these with your own analysis.*