# Amendment 01 to the 2026-08-19 Decision Protocol

**Date:** 2026-07-31
**Amends:** `docs/preregistration/2026-08-19-decision-protocol.md` (frozen 2026-07-09)
**Status:** filed BEFORE the look. No look has been run; no outcome observed.
**Subject:** 23 test-fabricated rows in `strategy_trials`, and a `n_trials`
resolution discrepancy discovered while investigating them.

This amendment is append-only. It does not alter the protocol's hypotheses,
gates, thresholds, families, or verdict branches. It corrects a data defect and
records a protocol/implementation discrepancy, both discovered before any
outcome was observable.

---

## 1. What happened

`tests/unit/scripts/test_run_r_strategies.py` resolved the ambient PostgreSQL
pool and wrote **23 seed rows into production `strategy_trials`**:

```
aaa  alpha  bbb  beta  ccc  flaky  heavy  listed_strat  unlisted_strat
strat_00 strat_01 … strat_13
```

Every name is a string literal in that test file. None is a roster sleeve. All
23 carry `domain = 'rstrat'`.

**Discovery path (load-bearing for integrity):** found on 2026-07-30 while
building an unrelated pytest chokepoint guard (PR #1580, which refuses ambient
mutating SQL under pytest), **not** while inspecting a DSR, a leaderboard, or
any look output. The discovery is causally independent of any result. The look
cannot be run before 2026-08-19 by protocol, so blindness here is structural
rather than attested.

## 2. Effect on the `rstrat` domain floor — real

`scripts/run_r_strategies.py` uses `domain_n_trials(db, "rstrat")` as its DSR
`n_trials` floor. That count read **63** where the true roster is **40**.

The honest magnitude, since the trial-count ratio badly overstates it: the DSR
penalty enters through the expected maximum of N standard normals, which grows
as ~√(2·ln N). So a **58% inflation in trial count moves the actual hurdle by
about 6.3%**:

| n_trials | expected-max null (`sr_zero`) | critical Sharpe @ DSR=0.95, n=252 |
|---|---|---|
| 63 (contaminated) | 2.531 | 2.759 |
| 40 (true roster)  | 2.370 | 2.586 |
| | | **bar drops 6.27%** |

Both floors are far below `DSR_TRIALS_CAP = 500`, so neither was clamped.

**Direction disclosure, stated plainly:** this correction makes promotion
*easier*. That is the direction a motivated reasoner would want, and it is
disclosed here rather than left for a reader to notice.

## 3. Effect on the 2026-08-19 look — NOT what was first believed

An earlier characterization of this defect (in the session that found it) said
the 23 rows corrupt a pre-registered input to the Aug-19 look. **That was
wrong, and the correction matters more than the original claim.**

- The protocol §"Frozen for look 1" pins **`global strategy_trials = 12`**.
- Gate 2 uses the **global** counter (`current_n_trials`), not the per-domain
  `rstrat` floor.
- 12 is exactly `options(11) + futures(1)` — the table's contents at freeze
  time. All 63 `rstrat` rows (both the 40 real and the 23 fabricated) were
  seeded **after** the 2026-07-09 freeze.

So the fabricated rows do not corrupt the *frozen* look-1 input.

### 3a. The discrepancy this uncovered (independent of the contamination)

`scripts/generate_decision_look.py` resolves `n_trials` as:

```python
n_trials = args.n_trials
if n_trials is None:
    n_trials = current_n_trials(SibylDatabase())   # LIVE global count
```

There is no documented invocation passing `--n-trials 12`. Run on defaults at
the Aug-19 look, Gate 2 would therefore use the **live global count — 75 before
this amendment, 52 after** — against a protocol that froze look 1 at **12**.

That is a ~6× deviation from the frozen value, it exists **independently of the
contamination**, and it would be silent: the look prints its `n_trials`, but
nothing compares it to the frozen 12.

**This amendment does not resolve that discrepancy** — doing so would change a
frozen gate input, which is exactly what an amendment filed by the person who
found it should not do unilaterally. It is recorded here so the operator
resolves it explicitly before the look, with the two readings on the table:

1. **Frozen reading** — pass `--n-trials 12` at look 1, per "Frozen for look 1".
2. **As-of reading** — use the live count, per "DSR at any look uses the
   `strategy_trials` count as of that look date".

The protocol text supports both; §"Frozen for look 1" and the "as of that look
date" sentence are in tension for look 1 specifically. Under either reading the
quarantine in §4 is correct, because fabricated rows belong in neither count.

## 4. Action taken

**Set A — `strategy_trials` (23 rows): QUARANTINED, not deleted.**

`strategy_trials` is append-only, and its monotonic `COUNT(*)` guarantee holds
*because* nothing is ever deleted — a DELETE would have silently broken the
invariant the module documents. Instead each row's `reason` becomes
`quarantine:test_fabrication_20260731`, and the counters exclude any
`quarantine:`-prefixed row. The audit trail stays **inside** the database and
the action reverses with a single UPDATE.

- Applied by `scripts/quarantine_test_strategy_trials.py` (enumerated names, no
  pattern matching — a regex like `^strat_\d+$` is one careless edit away from
  quarantining a real sleeve).
- Row-level backup: `data/excised_test_strategy_trials_20260730.json`
  sha256 `162c71a117723f90c8a1174a07c0bc13a0b5e403eba97d52a2dde1729d91c825`
- `rstrat` domain floor: **63 → 40**. Global: **75 → 52**.

**Set B — `festina_fill_costs` (5 rows): DELETED.**

Not a pre-registered input (an operator-facing net-of-cost TCA readout is its
only consumer), and no append-only invariant attaches to it.

- Rows attached to `run_id` 7 and 9 — genuine Festina runs of 2026-04-21 and
  2026-05-05 — but stamped **49–63 days later**, while all 45 real rows land
  within 1 day of their run. A fill for an April run cannot be placed in June.
- They were **85% of the table's share volume**: 1,170 phantom shares against
  206 real (one test's AAPL 500 BUY + 500 SELL is 1,000 of them).
- Backup: `data/excised_test_festina_fill_costs_20260730.json`
  sha256 `39e07f9dccc04a9955313e60ce78389ea537019b68daa21899f52686b68258b1`
- Parent `festina_runs` rows 7 and 9 untouched. After: 45 rows, 206 shares.

## 5. Standing policy (symmetric, adopted here)

1. A row proven **beyond reasonable doubt** to be test-fabricated is corrected
   whenever discovered **before a look**, in **either direction** — whether the
   correction makes a gate easier or harder. Correcting only the errors that
   hurt would bias the permanent record toward pessimism, which is its own
   miscalibration, and selecting corrections by the sign of their effect is
   itself a researcher degree of freedom.
2. The burden of proof stays high and checkable: named rows, a stated origin in
   version-controlled test source or a temporal impossibility, and a row-level
   backup. "Looks wrong" is not sufficient.
3. **The window closes at first outcome observation.** After a look has been
   run, a discovered defect becomes a disclosure appended to that look's
   record — never a mutation of its input.
4. Every such correction is filed as a numbered amendment in this directory
   before it is applied.

## 6. Recurrence guard

PR #1580 makes `sibyl.db.get_db()` refuse mutating SQL under pytest, raising a
`BaseException` so the codebase's fail-soft `except Exception` chains cannot
swallow it. A measurement sweep found **198 tests reaching real state**; the
guard plus a root-level conftest seal brought that to zero, with the full
27,680-test suite green.

That guard is also what found Set B: it was invisible to the sweep that
designed it, because the `festina_fill_costs` writer passes psycopg2 a **bytes**
query and `str(b"INSERT …")` begins with `B"`, so a leading-keyword check saw no
verb. The chokepoint caught a writer the audit could not.

---

*Filed 2026-07-31, before any 2026-08-19 look output existed.*
