# OPS_TICKET #1674 — reconciliation_escalation / trip 210 / crypto — CLOSE-OUT

**Date:** 2026-06-11  **Session:** dispatch-43  **Disposition:** `[needs-human]` cleanup only — **the root cause is now fully fixed in merged `main`.** No code change is warranted. The only remaining actions are operator housekeeping: close three now-stale PRs and this ticket.

## TL;DR

OPS_TICKET #1674 is the **9th** recurrence of the well-characterized `reconciliation_escalation` phantom — a *test-pollution* artifact, not a real kill-switch incident. Unlike the prior eight (handed to dispatch-31/34/35/36/37/38/40/41), the world **changed during this investigation**: the entire mitigation stack — six layers plus the source suppression — is now **merged to `main`**, and the red-`main` regression their interaction created (#861 ↔ #868) was fixed by **#888**, which merged mid-session (`51f22e5a`).

Net: there is nothing left to build. Both vectors that generate this phantom are sealed in `HEAD`, and `main` is green. This ticket reached a dispatch session only because it was **queued before #862's converter-drain merged** — a one-time, self-clearing residue.

See also: triage runbook `docs/runbooks/reconciliation_escalation_phantom.md` (#867, merged) and home-memory `project_reconciliation_escalation_noise.md`.

## What trip 210 is

`trip_id=210` / `domain=crypto` / `reason=reconciliation_escalation` / `origin=kill_switch_no_playbook` is **byte-for-byte** the row written by a unit test:

```
tests/unit/learning/test_kill_switch_investigator.py::TestDedup::test_force_bypasses_dedup  (line 247)
    sub.handle(trip_id=210, payload=_trip_payload(), domain="crypto")
```

`_trip_payload()` defaults `reason="reconciliation_escalation"`, `value=3.0`, `threshold=3.0` (hence the misleading "300%/300%" render — value==threshold==3, a COUNT, not a ratio). The ticket's `note` ("kill-switch trip had no prior playbook and produced no fix") is the literal string hard-coded in `_enqueue_gap_ticket`. Pre-fix, that method newed up a bare `ResearchQueue()` (bypassing the subscriber's `db=None` opt-out) and wrote a real row to any reachable PG — so the unit-test trip ids surface 1:1 as phantom OPS_TICKETs.

## The fix is complete and merged (7 PRs)

| PR | Commit | Layer | Status |
|---|---|---|---|
| #861 | `5c914db4` | Classification: `BENIGN_NO_FIX_REASONS={"reconciliation_escalation"}` → no-diff path skips the gap-ticket enqueue for benign reasons | **merged** |
| #862 | `cb36c0b2` | Converter drains benign `kill_switch_no_playbook` tickets instead of routing → clears the backlog, stops future dispatch sessions burning on a no-op | **merged** |
| #863 | `506a5a19` | Surfacing: `format_trigger_metric` renders value/threshold per-reason (kills the misleading "300%/300%") | **merged** |
| #867 | `0d550817` | Triage runbook for this phantom | **merged** |
| #868 | `4fda2135` | **Test-source seal**: autouse fixture no-ops `ResearchQueue.enqueue` for the learning unit suite → the `trip 210` test can no longer write a phantom row | **merged** |
| #886 | `da364399` | **Real-trip source seal**: paper-mode guard in `live_trader.py` — a persistent recon-critical in PAPER mode no longer trips the kill switch (the genuine gmk vector, trip 706, positions_open=9) | **merged** |
| #888 | `51f22e5a` | **Red-`main` fix**: reconciles #868's seal-characterization test with #861's benign-skip (repoints it onto a non-benign `drawdown` reason; adds a test pinning #861's skip contract) | **merged (mid-session)** |

**Two source vectors, both now sealed in `HEAD`:**
- *Test pollution* (trip 210 and siblings 301/320/221/440/…) → #868.
- *Real gmk paper recon false-positive* (trip 706/weather-paper non-empty book) → #886.

## Verification

- Before fast-forwarding to `origin/main`, the worktree (off the pre-#888 main) was **red**: `tests/unit/learning/test_gap_ticket_isolation.py::test_no_diff_path_carries_phantom_signature` failed `assert 0 == 1` (the #861↔#868 conflict).
- After `git merge --ff-only origin/main` (brings in #888, `51f22e5a`): **`tests/unit/learning/test_gap_ticket_isolation.py` → 3 passed.** Main is green.

## Why this session adds no code

Every locus is merged or claimed; both phantom sources are sealed; `main` is green. A new layer would be pure duplication and merge friction. This matches the consistent finding across dispatch-37/40/41 — the blocker was always human merge, and that merge has now happened.

## Recommended operator housekeeping (no code; human-only actions)

1. **Close OPS_TICKET #1674** — resolved in merged code; the ticket is a pre-#862-drain queued residue.
2. **Close the two stale sibling handoffs** — **#881** (dispatch-40, OPS #1694) and **#882** (dispatch-41, OPS #1701). Both recommended "merge the six PRs"; that is now done. This close-out supersedes them.
3. **Close (or trim) PR #854** (dispatch-31, DRAFT, CONFLICTING). Its two goals are now redundant: the test-pollution hermeticity is covered by #868's seal, and the benign-skip by #861. The only piece *not* in any merged PR is `ResearchQueue.find_open_by_payload` (enqueue-time idempotency dedup) — marginal, since the investigator already 24h-dedups at the artifact layer. Cherry-pick that one method only if belt-and-suspenders idempotency is wanted; otherwise close #854.
4. **Real-trip source suppression is already done** by #886 (paper-mode guard) — the item previously parked as "Rich's call" has landed. No further source work pending.

## If you are handed OPS_TICKET #1675+ with this signature

It is the same phantom, and as of `51f22e5a` it is **fully closed in merged `main`** — #862's converter now *drains* these before they reach a dispatch session, so a fresh one should not arrive at all. If one does, it is residue queued before #862 merged: confirm trip-id ↔ unit-test mapping, close the ticket, do **not** re-investigate or add a layer.
