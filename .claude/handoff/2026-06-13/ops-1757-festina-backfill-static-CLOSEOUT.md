# OPS_TICKET #1757 — `sibyl-festina-backfill.service` static/inactive

**[needs-human] — handoff/close-out. No code change; remediation is operational (deploy gmk + close ticket).**

## TL;DR

`sibyl-festina-backfill.service` is a **`static` timer-driven oneshot** — the Festina
autofit backfill, fired by its sibling `sibyl-festina-backfill.timer` ahead of the
weekly `sibyl-festina-run` (Tue 09:00). It has **no `[Install]` block** by design
(`[Unit]` + `[Service]` only), so it sits `UnitFileState=static` / `inactive (dead)`
with an empty journal between fires — its **intended idle state**, not a failure.

This unit is the **doubly-canonical** member of the static-false-positive class: it is
the unit named in **OPS #1738 / PR #913** (the fix that taught the digest's
`synthesize_cause_hint` to stop advising the *impossible* "verify it's enabled" for a
static unit) **and** in **OPS #1739 / PR #914**'s premise-lock list. The ticket payload
is byte-for-byte the shape already suppressed and regression-tested on `main`.

The cause_hint in the payload — *"…the unit has never started (UnitFileState=static).
Verify it's enabled (`systemctl is-enabled …`)…"* — is the **pre-#913 fallback**
(`service_failure_digest.py:399-403`). On current code a `static` unit never reaches
that branch: `synthesize_cause_hint` hits the honest static branch (`:373`) first and
returns a hint that points at the sibling `.timer`. The presence of the old text proves
the ticket was emitted by **stale gmk digest code** (pre-#908, merged 2026-06-12; today
is 2026-06-13).

## Verified against HEAD `ee149966` (all fix commits are ancestors)

| Check | Result |
|---|---|
| `is_failure` skips the exact payload | ✓ `static ∈ _NOT_ENABLED_STATES` (`service_failure_digest.py:90`), checked at `:429` **before** the oneshot grace branch (`:431`) → returns `False` → `gather_failures` never tickets it |
| Unit test (skip is a failure-skip, not signal loss) | ✓ `test_inactive_static_is_not_failure` (`:190`) + `test_inactive_static_oneshot_is_not_failure` (`:209`); `failed` still always reported (`test_failed_static_is_still_failure`) |
| End-to-end test for this class | ✓ `test_static_timer_oneshot_is_not_gathered` (`:735`) → `gather_failures()==[]` for the `{static, oneshot, inactive/dead}` payload |
| Honest cause_hint — **names this unit** | ✓ `test_ticket_1738_shape_static_timer_oneshot` (`:289`) asserts the hint for `sibyl-festina-backfill.service` points at `sibyl-festina-backfill.timer` and **never** says `is-enabled`/`enable --now <service>` (PR #913 `bec26070`) |
| Premise-lock — **names this unit** | ✓ `sibyl-festina-backfill` ∈ `STATIC_TIMER_ONESHOTS` (`tests/unit/deploy/test_static_timer_oneshots.py:51`); guards that the `.service` stays `[Install]`-less + `Type=oneshot` and its `.timer` carries the `[Install]` (PR #914 `7c91f441`) |
| Triage doc names unit + payload + diagnosis | ✓ `deploy/SYSTEM_UNITS_TRIAGE.md:188` names the unit; `:200-205` documents this exact payload → "means gmk is running pre-#908 digest code" + operational remediation |
| No second ticketing path | ✓ only `run_digest → gather_failures → is_failure` enqueues OPS_TICKETs |

## Why no code change

Every locus that could prevent or better-surface this is already merged and **explicitly
names `sibyl-festina-backfill`**:

- `is_failure` static-skip — PR #908 (`afb655be`), + tests `:190`/`:209`/`:735`.
- honest static `cause_hint` — PR #913 (`bec26070`), + test `:289` (names this unit).
- premise-lock that the unit stays static-with-sibling-timer — PR #914 (`7c91f441`),
  list at `test_static_timer_oneshots.py:51` (names this unit).

The one remaining doc nit for this class — the triage doc's remediation bullet that
conflates "sync the digest unit" with "restart daemons" (the digest is a `Type=oneshot`,
no daemon to restart) — is **already claimed by open PR #927** (dispatch-64, OPS #1756).
A new code/test change here would duplicate merged work; a triage-doc edit would conflict
with #927. So this PR carries only a close-out handoff, matching the sanctioned
handoff-only precedent (PR #921 for OPS #1753, same class, one ticket prior).

## Operator action

1. **Deploy the merged digest to gmk** — `scripts/deploy-local.sh` (or `git pull` +
   `uv sync` on gmk). The digest is a `Type=oneshot` fired by a timer, so it re-imports
   the on-disk `sibyl` package on its next fire — **no daemon restart needed for the
   digest itself**. The next fire then emits **zero** tickets for this whole
   #1734 → #1757 static cluster.
2. **Close OPS #1757** — covered in `main`, not a defect.
3. Optional: land #927 (sharper triage remediation) and #917 (sharper manual-oneshot
   hint) — not required to drain the cluster.

To confirm the backfill is actually firing on schedule, check its **timer**, not the
service: `systemctl is-enabled sibyl-festina-backfill.timer && systemctl list-timers
sibyl-festina-backfill.timer`. (The digest scans `.service` units only — a dead *timer*
is a scheduling fault it does not catch.)

## Next one (#1758+ of this shape)

`unit_file_state ∈ {static, disabled, masked}` + `inactive` + empty journal ⇒ stale-code
false positive. **Don't re-investigate — deploy gmk + close.** Distinct, genuinely-real
shapes that still warrant a fix: a `failed` unit (always reported — see OPS #1743/#920),
an `enabled` unit that never started (OPS #1735/#909, #1742/#919), or
`load_state=not-found` for a repo-present unit (cross-scope phantom — OPS #1741/#918,
#1755/#923).
