# OPS_TICKET #1758 — `sibyl-festina-run.service` static/inactive

**[needs-human] — handoff/close-out. No code change; remediation is operational (deploy gmk + close ticket).**

## TL;DR

`sibyl-festina-run.service` is the **weekly Festina conviction-composite production
run** (ADR-002) — a **`static` timer-driven oneshot** fired by its sibling
`sibyl-festina-run.timer` (Tue 09:00 America/Chicago, `Persistent=true`). It has **no
`[Install]` block** by design (`[Unit]` + `[Service]` only — its `.timer` carries the
`[Install]`), so it sits `UnitFileState=static` / `inactive (dead)` with an empty journal
between weekly fires — its **intended idle state**, not a failure.

This unit is the **original, most-canonical** member of the static-false-positive class:
it is the unit named in **OPS #1739 / PR #914** — the PR that *created* the premise-lock
test and the triage-doc section for this whole class. The ticket payload is byte-for-byte
the shape already suppressed and regression-tested on `main`.

The cause_hint in the payload — *"…the unit has never started (UnitFileState=static).
Verify it's enabled (`systemctl is-enabled sibyl-festina-run.service`)…"* — is the
**pre-#913 fallback** (`service_failure_digest.py:399-403`). On current code a `static`
unit never reaches that branch: `synthesize_cause_hint` hits the honest static branch
(`:373`) first and returns a hint pointing at the sibling `.timer`. The presence of the
old text proves the ticket was emitted by **stale gmk digest code** (the #908/#913/#914
fixes merged 2026-06-12; today is 2026-06-13). This is exactly the recurrence that PR
#928's close-out (OPS #1757, the sibling `festina-backfill`) named as "the next one
(#1758+) of this shape."

## Verified firsthand against HEAD `ee149966` (all fix commits are ancestors)

I fed the exact #1758 props through current code (`is_failure` + `synthesize_cause_hint`,
`InactiveExitTimestampMonotonic=0` "never started" worst case):

- `is_failure(...)` → **`False`** (SUPPRESSED — `gather_failures` never tickets it).
- `synthesize_cause_hint(...)` → the honest static hint, which **points at
  `sibyl-festina-run.timer`** and contains neither `is-enabled sibyl-festina-run.service`
  nor the impossible `enable --now sibyl-festina-run.service`.

| Check | Result |
|---|---|
| `is_failure` skips the exact payload | ✓ `static ∈ _NOT_ENABLED_STATES` (`service_failure_digest.py:90`), checked at `:429` **before** the oneshot-grace branch (`:431`) → returns `False` |
| Skip is a failure-skip, not signal loss | ✓ `test_inactive_static_is_not_failure` (`:190`) + `test_inactive_static_oneshot_is_not_failure` (`:209`); a `failed` static unit is still always reported (`test_failed_static_is_still_failure` `:201`) |
| End-to-end test for this class | ✓ `test_static_timer_oneshot_is_not_gathered` (`:735`) → `gather_failures()==[]` for the `{static, oneshot, inactive/dead}` payload |
| Honest cause_hint code path | ✓ `test_ticket_1738_shape_static_timer_oneshot` (`:289`) exercises the **unit-name-agnostic** static branch (`:373`) — keyed purely on `UnitFileState=static` + `ActiveState=inactive`, the same line `festina-run` hits (verified above), so no per-unit test is needed |
| Premise-lock — **names this unit (first entry)** | ✓ `sibyl-festina-run` ∈ `STATIC_TIMER_ONESHOTS` (`tests/unit/deploy/test_static_timer_oneshots.py:51`); guards that the `.service` stays `[Install]`-less + `Type=oneshot` and its `.timer` carries the `[Install]` (PR #914 `7c91f441`) |
| Triage doc — **this unit is the primary worked example** | ✓ `deploy/SYSTEM_UNITS_TRIAGE.md:187-188` names `sibyl-festina-run.service` (weekly, fired by `sibyl-festina-run.timer`); `:203` lists OPS #1739 in the "means gmk is running pre-#908 digest code" set; `:213` gives the operator the `sibyl-festina-run.timer` health check |
| No second ticketing path | ✓ only `run_digest → gather_failures → is_failure` enqueues OPS_TICKETs |

Targeted suite green here: `tests/unit/deploy/test_static_timer_oneshots.py` +
`tests/unit/research/test_service_failure_digest.py` → **58 passed**.

## Why no code change

Every locus that could prevent or better-surface this is already merged and **explicitly
names `sibyl-festina-run`** (it is the *origin* unit of this class, not a late add-on):

- `is_failure` static-skip — PR #908 (`afb655be`), + tests `:190`/`:209`/`:735`.
- honest static `cause_hint` — PR #913 (`bec26070`), + the unit-name-agnostic test `:289`.
- premise-lock that the unit stays static-with-sibling-timer — PR #914 (`7c91f441`),
  first entry of the list at `test_static_timer_oneshots.py:51`; same PR added the triage
  section that uses this unit as its primary example.

A new code/test change here would duplicate merged work. The one open doc nit for this
class — the triage doc's remediation bullet conflating "sync the digest unit" with
"restart daemons" (the digest is a `Type=oneshot`, no daemon to restart) — is **already
claimed by open PR #927** (dispatch-64, OPS #1756); a triage-doc edit here would conflict
with it. So this PR carries only a close-out handoff, matching the sanctioned
handoff-only precedent (PR #928 for OPS #1757 and PR #921 for OPS #1753 — same class, both
one ticket prior).

## Operator action

1. **Deploy the merged digest to gmk** — `scripts/deploy-local.sh` (or `git pull` +
   `uv sync` on gmk). The digest (`sibyl-service-failure-digest.service`) is a
   `Type=oneshot` fired by a timer, so it re-imports the on-disk `sibyl` package on its
   next fire — **no daemon restart needed for the digest itself** (`git pull` suffices;
   the oneshot self-heals next fire). The next fire then emits **zero** tickets for this
   whole #1734 → #1758 static cluster.
2. **Close OPS #1758** — covered in `main`, not a defect.
3. Optional: land #927 (sharper triage remediation), #921/#928 (sibling close-outs), and
   #917 (sharper manual-oneshot hint, already merged) — none required to drain the cluster.

To confirm the weekly run is actually firing, check its **timer**, not the service:
`systemctl is-enabled sibyl-festina-run.timer && systemctl list-timers
sibyl-festina-run.timer`. (The digest scans `.service` units only — a dead *timer* is a
scheduling fault it does not catch.)

## Meta — the cluster is producer-saturated; the recurrence is purely a deploy lag

#1758 is the **second festina static-oneshot recurrence in two days** (yesterday:
`festina-backfill` #1757 → #928; today: `festina-run` #1758). Both — and the whole
#1734 → #1758 run — share one root cause: **gmk has not pulled the merged digest code**.
Until it does, every digest fire re-tickets each idle static `.service`, and each ticket
spawns a dispatch session that (correctly) finds it covered in `main` and writes a
close-out. There is no further code fix that breaks this loop from `main` — the lever is
operational (step 1 above). Worth an operator note: a single gmk deploy retires the entire
backlog at once.

## Next one (#1759+ of this shape)

`unit_file_state ∈ {static, disabled, masked}` + `inactive` + empty journal ⇒ stale-code
false positive. **Don't re-investigate — deploy gmk + close.** Distinct, genuinely-real
shapes that still warrant a fix: a `failed` unit (always reported — see OPS #1743/#920),
an `enabled` unit that never started (OPS #1735/#909, #1742/#919), or
`load_state=not-found` for a repo-present unit (cross-scope phantom — OPS #1741/#918,
#1755/#923).
