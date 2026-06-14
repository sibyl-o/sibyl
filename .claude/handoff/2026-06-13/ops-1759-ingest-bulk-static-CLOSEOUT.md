# OPS_TICKET #1759 — `sibyl-ingest-bulk.service` static/inactive

**[needs-human] — handoff/close-out. No code change; remediation is operational (deploy gmk + close ticket).**

## TL;DR

`sibyl-ingest-bulk.service` is the **NFL bulk R data ingestion** job
(`ExecStart=/usr/bin/Rscript .../domains/nfl/ingestion/ingest_bulk.R`,
`Type=oneshot`, `Conflicts=sibyl-ingest-odds.service sibyl-ingest-news.service`).
Its `[Unit]` description says it outright: *"manual trigger only."* It has **no
`[Install]` block AND no sibling `.timer`** — so it sits `UnitFileState=static` /
`inactive (dead)` with an empty journal until an operator runs `systemctl start`
(or it's pulled in as a dependency). That is its **intended idle state**, not a failure.

This is the **population-2 (operator-triggered / timer-LESS) static oneshot** — the
*lone* member of that sub-class, distinct from the ~19 population-1 timer-driven static
oneshots (`festina-run`, `festina-backfill`, `equities-rebalance`, …). It is the unit
named in **OPS #1740 / PR #917** — the PR that *created* the honest manual-oneshot
`cause_hint` and its regression test. The #1759 ticket payload is byte-for-byte the shape
already suppressed and regression-tested on `main`.

The cause_hint in the payload — *"No journal history and ActiveState=inactive — the unit
has never started (UnitFileState=static). Verify it's enabled (`systemctl is-enabled
sibyl-ingest-bulk.service`)…"* — is the **pre-#917 fallback branch**
(`service_failure_digest.py:440`). On current code a `static` unit never reaches that
branch: `synthesize_cause_hint` hits the honest static branch (`:413`) first and returns a
hint that explicitly says a manual oneshot *has no timer and inactive is correct*. The
presence of the old text proves the ticket was emitted by **stale gmk digest code** (the
#908/#917 fixes are ancestors of HEAD `2fcd3e43`; today is 2026-06-13). This is exactly
the recurrence that PR #929's close-out (OPS #1758) named as "the next one (#1759+) of
this shape."

## Verified firsthand against HEAD `2fcd3e43` (all fix commits are ancestors)

I fed the **exact #1759 props** through current code:

```python
props = {"ActiveState": "inactive", "SubState": "dead", "Type": "oneshot",
         "UnitFileState": "static", "LoadState": "loaded"}
unit  = "sibyl-ingest-bulk.service"
is_failure(props)                                          # => False  (SUPPRESSED)
synthesize_cause_hint(props=props, journal_tail=[], unit=unit)
# => "Unit is `static` (no [Install] block) so it cannot be `systemctl enable`d. … a
#     manual/dependency-pulled oneshot has no timer and inactive is correct."
```

- `is_failure(...)` → **`False`** — `gather_failures` never tickets it.
- `synthesize_cause_hint(...)` → the honest static hint, which names the manual case and
  contains **neither** `is-enabled sibyl-ingest-bulk.service` **nor** the impossible
  `enable --now sibyl-ingest-bulk.service` (nor a non-existent `sibyl-ingest-bulk.timer`
  to chase).

| Check | Result |
|---|---|
| `is_failure` skips the exact payload | ✓ `static ∈ _NOT_ENABLED_STATES` (`service_failure_digest.py:98`), checked at `:499` **before** the oneshot-grace branch (`:501`+) → returns `False` |
| Skip is a failure-skip, not signal loss | ✓ `test_inactive_static_is_not_failure` (`:257`) + `test_inactive_static_oneshot_is_not_failure` (`:276`); a `failed` static unit is still always reported (`test_failed_static_is_still_failure` `:268`) |
| End-to-end test for this class | ✓ `test_static_timer_oneshot_is_not_gathered` (`:947`) → `gather_failures()==[]` for the `{static, oneshot, inactive/dead}` payload (unit-name-agnostic; `ingest-bulk` hits the identical path) |
| Honest manual-oneshot cause_hint — **names this unit** | ✓ `test_ticket_1740_shape_static_manual_oneshot` (`:385`) feeds `sibyl-ingest-bulk.service` and asserts the hint contains `manual` + `no timer` and **never** advises enabling the `.service` |
| Premise-lock **deliberately excludes** this unit | ✓ `tests/unit/deploy/test_static_timer_oneshots.py:46` — explicit *"Do NOT add `sibyl-ingest-bulk`"* comment (it is timer-LESS); `STATIC_TIMER_ONESHOTS` (`:51`) holds only the two festina timer-oneshots |
| Triage doc — this unit is the population-2 worked example | ✓ `deploy/SYSTEM_UNITS_TRIAGE.md:170` (skip table), `:193-196` (population 2, "no timer to check (OPS #1740)"), `:203` lists OPS #1740 in the "means gmk is running pre-#908 digest code" set, `:216-218` manual-oneshot remediation, `:223-226` names the guarding test |
| No second ticketing path | ✓ only `run_digest → gather_failures → is_failure` enqueues OPS_TICKETs |

Targeted suite green here: `tests/unit/deploy/test_static_timer_oneshots.py` +
`tests/unit/research/test_service_failure_digest.py` → **70 passed**.

## Why no code change

Every locus that could prevent or better-surface this is already merged and **explicitly
names `sibyl-ingest-bulk`** (it is the origin unit of the manual-oneshot sub-class, not a
late add-on):

- `is_failure` static-skip — PR #908 (`afb655be`), + tests `:257`/`:276`/`:947`.
- honest **manual-oneshot** `cause_hint` — PR #917 (`8fa06c8c`), + the named regression
  test `test_ticket_1740_shape_static_manual_oneshot` (`:385`). (#917 broadened the static
  branch #913 added so it no longer sends the operator chasing a non-existent timer.)
- premise-lock that deliberately **excludes** this timer-less unit — PR #914 (`7c91f441`),
  `test_static_timer_oneshots.py:46`; the triage section it added uses this unit as the
  population-2 example.

A new code/test change here would duplicate merged work. The one open doc nit for this
class — the triage doc's remediation bullet conflating "sync the digest unit" with
"restart daemons" (the digest is a `Type=oneshot`, no daemon to restart) — is **already
claimed by open PR #927** (dispatch-64, OPS #1756); a triage-doc edit here would conflict
with it. So this PR carries only a close-out handoff, matching the sanctioned handoff-only
precedent (PR #929 for OPS #1758, PR #928 for OPS #1757, PR #921 for OPS #1753 — same
class, all still open).

## Operator action

1. **Deploy the merged digest to gmk** — `scripts/deploy-local.sh` (or `git pull` +
   `uv sync` on gmk). The digest (`sibyl-service-failure-digest.service`) is a
   `Type=oneshot` fired by a timer, so it re-imports the on-disk `sibyl` package on its
   next fire — **no daemon restart needed for the digest itself** (`git pull` suffices;
   the oneshot self-heals next fire). The next fire then emits **zero** tickets for this
   whole #1734 → #1759 static cluster.
2. **Close OPS #1759** — covered in `main`, not a defect.
3. Optional: land #927 (sharper triage remediation) and #921/#928/#929 (sibling
   close-outs) — none required to drain the cluster.

Because `sibyl-ingest-bulk` is **manual-trigger-only**, there is **no timer to check** —
`inactive` is its normal resting state and nothing needs enabling. Run it on demand with
`sudo systemctl start sibyl-ingest-bulk.service` (it `Conflicts=` the scheduled
odds/news ingest, so stop those first if they're mid-run).

## Meta — the cluster is producer-saturated; the recurrence is purely a deploy lag

#1759 is the **fourth static false-positive in the #1734 → #1759 run** to reach a dispatch
session after the fixes merged (#1753 dx-live, #1757 festina-backfill, #1758 festina-run,
now #1759 ingest-bulk). All share one root cause: **gmk has not pulled the merged digest
code**. Until it does, every digest fire re-tickets each idle static `.service`, and each
ticket spawns a dispatch session that (correctly) finds it covered in `main` and writes a
close-out. There is no further code fix that breaks this loop from `main` — the lever is
operational (step 1 above). A single gmk deploy retires the entire backlog at once.

## Next one (#1760+ of this shape)

`unit_file_state ∈ {static, disabled, masked}` + `inactive` + empty journal ⇒ stale-code
false positive. **Don't re-investigate — deploy gmk + close.** Distinct, genuinely-real
shapes that still warrant a fix: a `failed` unit (always reported — OPS #1743/#920), an
`enabled` unit that never started (OPS #1735/#909, #1742/#919), or
`load_state=not-found` for a repo-present unit (cross-scope phantom — OPS #1741/#918,
#1755/#923).
