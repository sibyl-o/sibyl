# [needs-human] OPS_TICKET #2379 — weather `daily_loss` kill-switch trip (trip 1640): duplicate of an already-fixed class

**Status:** no new code change is the right fix. The complete, green, mergeable fix
already exists as **open PR #1449**. This ticket recurred only because that PR has
not landed on `main` yet. Action = **merge #1449**, then close OPS #2379 as a
duplicate of OPS #2354.

## TL;DR

- OPS #2379 (`origin=kill_switch_no_playbook`, payload `{"trip_id": 1640}`) is a
  weather `daily_loss` kill-switch trip with **no prior playbook** → the kill-switch
  investigator (KSI) minted a gap ticket.
- This is the **single-day sibling class** already handled by curated-playbook PR
  **#1449** ("fix(flywheel): curated playbook for weather daily_loss kill-switch
  trips (OPS #2354)", trip 1592, branch `claude/dispatch-97-2026-07-23`).
- #1449 is **OPEN, MERGEABLE, mergeStateStatus=CLEAN, not a draft, CI 11/11 green**
  (created 2026-07-24T00:24Z). It adds the exact `(signature=daily_loss,
  domain=weather)` curated entry keyed at signature level — so it covers **trip
  1640 identically to trip 1592**. There is no per-trip delta to fix.
- A second curated entry here would **textually conflict** with #1449 in all three
  of its files and produce a duplicate entry — the "scope-overlapping dispatch PR"
  rot class CLAUDE.md warns about. So no duplicate PR was opened. This matches the
  prior handoff-only precedent for "all fix loci already claimed by open PRs"
  (dispatch-40 → PR #881, reconciliation_escalation cluster).

## Trip 1640 evidence (`sibyl_events` id=1640)

```
channel=kill_switch  event_type=trip  domain=weather  created_at=2026-07-25T00:04:32Z
payload: reason=daily_loss  value=0.13298  threshold=0.10
         peak_equity_cents=120539  equity_at_trigger_cents=97533
         positions_open=1  orders_open=0  trace_id=078eb3bceae7
```

The book fell **13.3% in one session** ($1205.39 → $975.33), past the 10%
`max_daily_loss_pct` limit. This is a **correct halt of a losing paper book**, not a
kill-switch bug — exactly the diagnosis in the curated playbook. (Weather is 99%
paper per ADR-021; no live capital at risk.)

## Root cause of the recurrence (why the ticket exists)

`kill_switch_investigator.py` (~line 348) mints the gap ticket on the
`elif not playbooks:` branch — i.e. when `playbook_store.lookup_by_signature(
"kill_switch", "daily_loss", "weather")` returns empty. That lookup falls back to
`curated_playbooks.curated_lookup(...)`, which is empty for `(daily_loss, weather)`
**on `main` today**. PR #1449 adds that curated entry, so once it merges the lookup
returns non-empty and the `elif not playbooks` branch is no longer taken →
**future weather `daily_loss` gap tickets are suppressed** (and the investigator can
emit a real diagnosis). #1449 ships a green KSI end-to-end suppression test proving
this.

The gap ticket is minted **per `trip_id`**, so every weather `daily_loss` trip that
fired *before* #1449 lands (1592 → OPS #2354, 1640 → OPS #2379, and any others)
already carries its own ticket. Landing #1449 stops *new* ones; the already-minted
ones just need bulk-closing as covered.

## Recommended operator actions

1. **Merge PR #1449** (green, clean, mergeable) — this is the durable fix for the
   whole weather `daily_loss` class.
2. **Close OPS #2379** as a duplicate of OPS #2354 (same signature, fixed by #1449).
3. Bulk-close any other outstanding `kill_switch_no_playbook` weather `daily_loss`
   gap tickets as covered by #1449.

## Observation (out of scope — do NOT auto-draft)

This is the *second* weather `daily_loss` gap ticket generated while one fix PR sits
unmerged (1592, then 1640) — the same "duplicate tickets churn while the fix is
in-flight" shape as the reconciliation_escalation cluster. A durable dampener would
be to dedup `kill_switch_no_playbook` gap tickets by `(reason, domain)` signature
(or skip minting when an open fix PR already exists for the signature) rather than
only by `trip_id`. That touches KSI's gap-ticket path and needs operator sign-off;
it is deliberately **not** implemented here to keep this ticket minimal.

## Provenance

Investigated in worktree `sibyl-dispatch-100` (branch
`claude/dispatch-100-2026-07-24`). No code/test files were changed — the fix is
#1449; this is a surfacing/handoff artifact only.
