# Panel adjudication — weather truncated-local-day quarantine + read-path anchors

Raw legs: `.claude/handoff/2026-09-16/panel_raw_wxquar.md` (persisted before any judgment).

Round 1, all seven legs, `reasoning_effort=medium`. Two legs errored, recorded verbatim:

- **OpenAI (gpt-5.6-sol)** — `codex exit 1: ERROR: You've hit your usage limit. Visit https://chatgpt.com/codex/settings/usage to purchase more credits or try again at Sep 23rd, 2026 12:04 PM.`
- **DeepSeek (deepseek-v4-pro)** — `HTTP 402: Insufficient Balance`
- **Kimi (kimi-k3)** — delivered §1–§4 then `[WARN] Kimi (kimi-k3) stream interrupted: TimeoutError`. §5 never arrived. Its §1–§4 were the highest-yield of the round and are adjudicated below.

Five substantive legs: Gemini, Grok, GLM, Kimi, Mistral.

---

## A payload defect I caused, and what it invalidates

GLM's headline finding — "six of the 39 'passing' tests have no bodies… the test that
exists to catch it is empty" — is an artifact of **my payload**, not of the repository. To
fit the review I abbreviated six test bodies to `...` in FILE 8. The real file has full
bodies for every one of them.

```
$ ./.venv/bin/python -m pytest tests/unit/scripts/test_quarantine_weather_truncated_local_day.py -q
39 passed in 6.16s
$ grep -c '        \.\.\.$' tests/unit/scripts/test_quarantine_weather_truncated_local_day.py
0
```

GLM's mutation (a) is therefore adjudicated on the REAL file, not on its premise (see R4).
Kimi inherited the same artifact ("the fake's body is elided", "each `...` stub counted as
one") and was explicit that it was inferring. Recorded because it is the exact failure the
standing rule warns about, and this time I caused it.

---

## Findings FOLDED (correctness, fail-open, or a false claim)

### 1. CONFIRMED — "one to two days OLDER … at every hour" is FALSE (Grok, GLM, Kimi — 3 legs)

The `nws_fetcher` docstring claimed the freshest fetched day moves "one to two days OLDER
than the old code's, in every zone and at every hour". Grok and Kimi each produced a
counterexample; I ran the full cross-product rather than check their arithmetic:

```
$ .venv/bin/python scratchpad/wxquar_prose_check.py
  -> trainer: [0, 1]   bias_trainer: [1, 2]
  CLAIM 'one to two days OLDER ... at every hour' is FALSE for trainer (min=0)
```
(6 cities x 336 hourly instants; days-older is the set of `old_freshest - new_freshest`.)

For `train_from_api` the shift is **0 or 1** days — it is frequently EQUAL. "One to two"
holds only for `bias_trainer`. The safety property that actually holds, and that the test
pins, is **never newer**. Prose corrected to state both bounds per call site, and the
citation `test_reader_windows_never_move_newer` corrected — no test has that name
(Kimi §3.8); the class is `TestReaderWindowsNeverMoveNewer`.

### 2. CONFIRMED — the `git log -S` claim rots the moment this merges (Grok, GLM — 2 legs)

Docstring and the runtime warning both said `weather_settle:iem_delta_gt_3f` "appears in NO
committed file". `PRIOR_REASON` in this very file is that string, and a test pins it by
exact value, so after merge `git log -S` finds this script. The useful half — no merged
tool can restore those rows — stays true. Reworded to "no committed code WRITES it", in
both the docstring and the log line.

### 3. CONFIRMED — "a predicate that cannot see the defect it is named for" overclaims (GLM)

A structural predicate for the pre-`abeba5a41` fetcher defect does exist (`settled_at`
before that commit), so "cannot see" is false. The real and sufficient ground is deference
to #2125's recorded operator decision. Reworded to that ground.

### 4. CONFIRMED — the OPERATIONAL paragraph contradicted itself about the 171 (GLM)

It said their reason string "stays pointed at the pass that can restore them" and then, two
paragraphs later, that nothing can restore them. The second is true. First clause cut.

### 5. CONFIRMED — 76 city-days lose ALL ground truth and nothing said so (Kimi, Grok — 2 legs)

The census reported only *split* city-days. A city-day whose rows were all settled early and
agreed on one value is not a split, is flagged entirely, and leaves **zero** surviving rows
in measurement. Measured:

```
  city-days in scan: 330
  city-days that lose EVERY row (zero surviving ground truth): 76
  city-days that keep at least one surviving row: 254
  rows in the zero-survivor city-days: 1370
```

This is the single most operator-relevant number the report was missing — 76 of 330
station-days lose their ground truth entirely. Now computed in `classify()` and printed
before the execute gate.

### 6. CONFIRMED — the margin-only cohort was never measured (GLM, Kimi — 2 legs)

Rows settled after local midnight but inside the 60-minute publication margin are flagged.
Both legs asked for the size of that cohort, since it is the entire cost of adopting the
gate's margin. Measured: **18** of the 2,989. Now reported.

### 7. CONFIRMED — `_FLAG`'s SET clause was unpinned (Kimi M-A, headline)

The in-memory stand-in dispatches on `sql == script._FLAG` and then applies hardcoded
semantics, so mutating `SET quarantined = TRUE` to `FALSE` — or dropping
`quarantine_reason = %(reason)s`, or swapping the key column — changes no asserted output.
Kimi flagged its own inference as a caveat; the run settles it (see R2 below). Fixed with
golden full-text assertions on `_SCAN`, `_FLAG` and `_RESTORE`, which pin every character
of all three statements.

### 8. CONFIRMED — `REASON`'s value was unpinned (GLM 1d)

`PRIOR_REASON` had an exact-value assert; `REASON` had only distinctness. A reword between
an apply and a restore orphans rows by exactly the mechanism that orphaned the 171. Pinned
by value.

### 9. CONFIRMED — exit 0 on a torn write (Grok, GLM, Kimi — 3 legs)

`flagged != len(to_flag)` warned and returned 0; same for restore. This diverges from the
two siblings, which also return 0 — adopted anyway, because a partial apply reported as
success is the one outcome an operator cannot recover from by reading a count. Both paths
now return 1. The divergence is documented in the docstring.

### 10. CONFIRMED — "up to seven hours" is a PDT-only figure stated year-round (Kimi §3.2)

```
  PDT (Sep): UTC date differs from LAX local date for 7 of 24 hours
  PST (Dec): UTC date differs from LAX local date for 8 of 24 hours
```
Corrected to eight in `trainer.py` and `strategy_wrapper.py`. (`nws_fetcher`'s "4h Eastern
to 7h Pacific" is fine — it explicitly cites the measured September figures.)

### 11. CONFIRMED — the "FAIL CLOSED" heading describes the opposite of the scoreboard effect (Grok)

The rows are left IN measurement. The body says so; the heading did not. Retitled.

### 12. CONFIRMED — the margin equality is conditional (Kimi §3.4)

"cannot drift" holds only while neither side overrides `margin_minutes`. Qualified.

---

## Findings REFUTED by a run

### R-a. `float(realized_value)` / Decimal contamination — REFUTED (Gemini #1, Grok)

Both legs made this their concrete mutation: drop the `float()` cast, and production
`NUMERIC` -> `Decimal` produces phantom splits while float-only tests stay green.

```
$ ssh gmk "docker exec sibyl-db-1 psql -U sibyl -d sibyl -At -c \"SELECT data_type FROM information_schema.columns WHERE table_name='alpha_event_ledger' AND column_name='realized_value'\""
double precision
```

`double precision` is float8; psycopg maps it to Python `float`, never `Decimal`. There is
no Decimal on this column, so the premise fails. Two legs agreed and both were wrong about
the schema — kept as the round's clearest instance of weighting evidence over headcount.
(The cast stays: it is free, and it is correct for the `float`/`int` the driver can return.)

### R-b. "the change self-blocks the civil-day ratchet" — REFUTED (Kimi §3.5, flagged "could be HIGH")

Kimi reasoned that if `check_civil_day_basis.py` scans prose, the ~7 literal `.date()`
mentions this change adds to comments would fail a gate whose baseline cannot be amended.
Already run, and re-run after every prose edit:

```
$ ./.venv/bin/python scripts/check_civil_day_basis.py ; echo "exit=$?"
civil-day basis: 502 derivation site(s) across 10 rule(s)
clean: no new unnamed civil-day derivations
exit=0
```
502 sites (down from 505), 12 retired, zero new, `scripts/civil_baseline.txt` untouched.

### R-c. `quarantine_mlb_lookahead_rows.py` is a dangling citation — REFUTED (GLM §3.4, Kimi §3.6)

```
$ ls -1 scripts/quarantine_mlb_lookahead_rows.py
scripts/quarantine_mlb_lookahead_rows.py
```
The file exists; both citations resolve. Both legs correctly flagged it as unverifiable
from their context and asked me to check.

### R-d. Mistral's "naive `datetime.now(UTC)`" — REFUTED on the stdlib contract (rated CRITICAL)

`datetime.now(UTC)` cannot return a naive datetime; `UTC` is `datetime.UTC`. The scenario
requires a broken stdlib. No change.

### R-e. Mistral's margin+60 DST mutation, "both functions would be equally wrong" — REFUTED by run

The edit is inside `latest_closed_local_day` only, so `local_day_has_closed` does not move
with it and the identity test must break. See R1 below.

---

## Findings NOTED, deliberately not folded

- **Mistral (B): make the publication lag per-station.** No station in `CITY_STATIONS` is
  known to lag differently; adding per-station configuration on no evidence would be a
  knob nobody can set correctly. The constant is now pinned from both directions instead.
- **Grok / Kimi: refuse `--execute` when any row is unresolvable.** Measured 0 of 6,892
  today, so the gate would be inert. It is a real argument, but adding a refusal path with
  an override flag, neither of which any row exercises, is untested machinery guarding a
  condition that has never occurred. The warning already names the count. Left as an open
  item in the PR body rather than built blind.
- **GLM: file the ratchet gap** (the token matcher cannot see a civil day built from
  `.year/.month/.day` after `astimezone`). Real and worth a tracking issue; `gh issue
  create` is blocked for subagents (#2223), so the body is written to the scratchpad and
  its path is reported.
- **Kimi: NaN `realized_value`.** Possible in float8, but no NaN exists in the corpus and
  every value parsed. Not built on speculation.
- **Grok / GLM: rebuild `model_performance_series`.** Out of scope by design and by the
  sibling precedent; the script warns and names `rescore_scoreboard.py`.
- **GLM: hard-fail an empty training corpus.** A pre-existing property of both trainers
  (fetch exceptions already `continue` at DEBUG), not introduced here. Out of scope.

---

## Verdict

The predicate itself was not challenged by any leg. Gemini "Approve"; Grok "the quarantine
predicate itself … is the right shape"; GLM "the truncation seam: yes, strongly"; Kimi "the
predicate itself … defensible". Every folded item is a report, a prose claim, an exit code,
or a test pin — none changes which rows are flagged. The flagged population is **2,989**
before and after this round, re-derived from the live corpus with the script's own
`classify()`.

---

## Round-2 mutation results — the panel's own mutations, run

Eleven mutations named by the legs, each run against a test set that could
plausibly catch it. **Nine of eleven SURVIVED the original suite.** That is the
round's real yield: the eleven mutations I chose myself were all inside the
helper and the script, which is exactly where my tests were.

| # | leg | mutation | before | after |
|---|---|---|---|---|
| R1 | Mistral | `margin_minutes + 60` in `latest_closed_local_day` | CAUGHT (24 fail) | CAUGHT |
| R2 | Kimi | `_FLAG`: `SET quarantined = TRUE` -> `FALSE` | **SURVIVED** | CAUGHT |
| R3 | Grok+Kimi | `OBSERVATION_PUBLICATION_LAG_DAYS` 2 -> 3 | **SURVIVED** | CAUGHT |
| R4 | GLM | `classify`: `len(v["all"]) > 1` -> `>= 1` | CAUGHT | CAUGHT |
| R5 | Kimi | wall-clock/instant swap in `latest_closed_local_day` | **SURVIVED** | CAUGHT |
| R6 | GLM | wrapper `anchor - days=1` -> `days=0` | **SURVIVED** | CAUGHT |
| R6b | GLM+Kimi | wrapper: drop `anchor is None or` | **SURVIVED** | CAUGHT |
| R7 | GLM | trainer `range(LAG, n_days+LAG)` -> `-1` | **SURVIVED** | CAUGHT |
| R8 | Kimi | trainer fail-closed branch -> UTC fallback | **SURVIVED** | CAUGHT |
| R9 | GLM | `REASON` reworded | **SURVIVED** | CAUGHT |
| R10 | Kimi | `_FLAG`: drop `quarantine_reason = %(reason)s` | **SURVIVED** | CAUGHT |

R1 is the refutation of Mistral's own HIGH: it argued the identity test could not
see the mutation because "both functions would be equally wrong". The edit is
inside `latest_closed_local_day` only, so `local_day_has_closed` does not move
with it; 24 tests fail.

R4 is the refutation of GLM's headline: its premise was the empty test body in my
payload. Against the real file, `test_one_value_across_many_strikes_is_not_a_split`
fails as GLM expected it to.

All 22 mutations (round 1 + round 2) are CAUGHT against the final tree, with the
round-1 set re-run to confirm no regression.

### A mutation left applied by a killed harness

Stopping the first round-2 harness mid-run left R1 **applied** in the worktree.
My first verification missed it: I ran nine `grep`s in one block, and a `grep`
that matches nothing prints nothing, so the one silent line looked like the eight
that passed. Re-verified with a labelled `chk()` helper that prints `OK` or
`MISSING` per site, and every site is now confirmed by name. Before reverting it I
ran the suite with it applied — a free mutation test, 24 failures — which is what
settled Mistral's finding.

---

## What running the panel's mutation found that the panel did not

R5 (Kimi's wall-clock/instant swap) does not just survive — the test written to
catch it **fails on unmutated code**. The two functions genuinely disagree, and
the divergence is in the pre-existing merged one:

```
$ NYC, now=2026-11-01T09:00Z, margin=300
latest_closed_local_day -> 2026-10-31
local_day_has_closed('NYC', 2026-10-31, ...) -> False      # identity requires True
combine-midnight 2026-11-01 04:00Z (EDT);  +300min wall-clock -> 10:00Z, elapsed -> 09:00Z
```

`local_day_has_closed` adds its margin to an aware LOCAL datetime, which Python
evaluates in wall-clock terms; `latest_closed_local_day` subtracts it from the
instant. A margin spanning a DST transition gains or loses an hour.

**It cannot bite as configured.** US transitions are at 02:00 local and the
shipped margin is 60 minutes, so midnight-plus-margin is 01:00 local and the span
never reaches a transition. Pinned both ways by
`TestTheIdentityHasALimitAndItIsNotMine` — the gap at a spanning margin, and its
absence at the shipped one across every representative city and every hour of
both transition days. Not fixed here: `local_day_has_closed` is the merged
settlement gate and changing its arithmetic changes when contracts settle. That
is an ADR-029 follow-up.

The docstring's identity claim, which said the identity held "for every
resolvable city and every day", is corrected to state the limit.

---

## Counts after the fold — unchanged where it matters

```
scanned=6721  TO FLAG=2989  left=3732
city_days=330 splits=8 resolved=8 unresolved=0
emptied_city_days=76   margin_only=18
```

The flagged population is **2,989** before and after this round. Every folded item
was a report, a prose claim, an exit code or a test pin; none moved a row.

---

# ROUND 2 (scoped to the folds)

The round-1 folds made the head unreviewed, so a second scoped round ran on the
folded hunks only. Same seven legs. OpenAI capped again (verbatim: `codex exit 1:
ERROR: You've hit your usage limit ... try again at Sep 23rd, 2026 12:04 PM.`),
DeepSeek again `HTTP 402: Insufficient Balance`. Five substantive legs.

## FOLDED

### 13. CONFIRMED — both new counters had ZERO assertions (Grok, GLM, Kimi, Mistral — 4 legs)

Four legs independently named the same mutation: drop `margin_minutes=0` from the
second oracle call and it repeats the first, which already returned False for
every row reaching that line, so `margin_only` becomes identically 0 — a
plausible number, suite green. Same for `emptied_city_days` via
`if not v["survivors"]` -> `if not v["all"]` (a bucket only exists once a row is
in it, so it is never true). I had added two counters the whole fold existed to
surface and asserted neither.

Run before the fix:
```
SURVIVED N1 margin probe uses the default margin
SURVIVED N2 emptied keys on 'all' not 'survivors'
```
Four new tests added; both now caught, along with `emptied_rows` and the
interpolated margin.

### 14. CONFIRMED — the torn apply COMMITTED, then exited 1 (Grok, GLM — 2 legs)

A defect I introduced in round 1. The warning told the operator to "re-run the
dry-run and reconcile", and `_SCAN`'s `NOT COALESCE(quarantined, FALSE)` makes
that impossible: the rows just flagged are invisible to every later scan, so the
only route back was `--restore`, which the warning never named. Exit 1 plus a
committed partial state is the worst of the three options — it signals failure
AND leaves a ledger that no longer matches the approved artifact.

Now raises `_TornApply` inside `db.transaction()`, which is documented
"auto-commit on success, rollback on error" and does exactly that (`src/sibyl/db.py:209`).
Nothing is flagged, the instruction to re-run the dry-run becomes true, and
`main()` still returns 1. Driven by `test_a_torn_apply_rolls_back_and_exits_non_zero`,
which required teaching the in-memory stand-in to roll back — otherwise the test
would have asserted the harness rather than the script.

### 15. CONFIRMED — "1,370 rows" had no producing mechanism (Grok, GLM, Kimi — 3 legs)

The figure was real — I measured it — but with a separate stdlib script, and
`classify()` could not produce it, because `city_days` holds sets of values and a
row count is not recoverable from a set. Three legs refused it on exactly that
ground, one calling it "fabricated-adjacent". Correct refusal. `classify()` now
carries `rows_per_city_day` and returns `emptied_rows`; the script prints 1,370
itself, matching the independent measurement.

### 16. CONFIRMED — `emptied` computed the names and discarded them (Grok, GLM — 2 legs)

`sorted(...)` built an ordered list of `(city, date)` and only `len()` was
returned — the dead `sort` being the tell. `splits_unresolved` logged identities;
the larger cohort logged a bare count. The names are now returned and logged.

### 17. CONFIRMED — "60-minute" hardcoded in prose beside a call using the default (Grok, GLM, Kimi — 3 legs)

The report said "60-minute publication margin" while the oracle call took the
gate's default. If the default ever moved, the count would follow it and the
sentence would lie. `classify()` now returns `margin_minutes` and the report
interpolates it.

### 18. CONFIRMED — `emptied_city_days` said "scanned", means "checked" (GLM, Kimi — 2 legs)

An unresolvable row is scanned but never enters a bucket and is never flagged, so
a city-day holding one is counted as emptied while that row stays in measurement.
Vacuous on this corpus (0 unresolved of 6,892) and now worded precisely. Also
"These are not 'splits'" -> "not necessarily", since a zero-survivor split would
be both.

### 19. Torn RESTORE was untested (found by my own mutation, not by a leg)

```
SURVIVED N5 torn restore returns 0
```
Not rolled back, deliberately: `_RESTORE` is idempotent, so a partial restore is
re-runnable, and rolling back would undo legitimate work in the benign
over-count case Kimi described. It must simply not report success. Now tested.

## REFUTED by a run

### R-f. Kimi: "raw aware + timedelta PRESERVES the instant" — REFUTED

Kimi argued my DST comment misattributes the mechanism, since adding a timedelta
to an aware datetime is instant arithmetic. Not for `ZoneInfo`:

```
closes_at        : 2026-11-01 00:00:00-04:00 -> UTC 2026-11-01 04:00:00+00:00
closes_at + 300m : 2026-11-01 05:00:00-05:00 -> UTC 2026-11-01 10:00:00+00:00
elapsed would be : 2026-11-01 09:00:00+00:00
'preserves the instant' -> False
```
The wall time is kept and the offset re-resolved (-04:00 -> -05:00), so the
instant moves by an hour. That is exactly what the comment says. Kimi's claim
holds for a fixed-offset tzinfo, not for `ZoneInfo`. Comment unchanged.

### R-g. Gemini: SQL text pinning is "an anti-pattern"; constant pinning is "assert 2 == 2"

The only leg to oppose the pins, and it did not engage the reason they exist: the
in-memory stand-in dispatches on `sql == script._FLAG`, so the suite follows the
constant wherever it moves — which is why R2/R9/R10 survived. Grok, GLM, Kimi and
Mistral all independently judged the pins right *for this file* and named the same
eventual replacement (a real-Postgres round trip). `REASON` is a wire format
matched by `_RESTORE`; pinning it is protocol pinning, and the 171 orphaned rows
are the existence proof. Pins kept; the integration-test path recorded as the way
to loosen them later.

Gemini also argued exit 1 "will crash pipelines that expect graceful
degradation", then answered Q4 with "I would ship returning 1". Self-contradictory
within one review; the four other legs were unanimous for exit 1.

## NOTED, not folded

- **Kimi: `_RESTORE` lacks `AND COALESCE(quarantined, FALSE)`**, so a row manually
  un-flagged without clearing the reason inflates `rowcount` and false-positives
  the tear. Real but speculative — it requires a hand-edit that clears one column
  and not the other, and the fix changes a pinned statement whose current form
  was reviewed. Recorded for the operator, not changed under a second fold.
- **GLM/Kimi: assert the stand-in saw only the pinned statements.** Reasonable;
  the golden pins already make an unrecognised statement an `AssertionError` in
  the fake.
- **Mistral: per-station publication lag.** No evidence any station differs.

## Counts after round 2 — still unchanged

```
scanned=6721  TO FLAG=2989  left=3732
city_days=330 splits=8 resolved=8 unresolved=0
emptied_city_days=76  emptied_rows=1370  margin_only=18  margin_minutes=60
```

28 mutations across three rounds, all caught. No fold in either round moved a row.
Per the standing rule, the verdict is posted on this head; no third round.
