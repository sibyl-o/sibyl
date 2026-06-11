# OPS_TICKET #1691 — `reconciliation_escalation` phantom (trip 221/nhl) — CLOSE-OUT

**Conclusion: already fixed in merged `main`. No code change. Operator action: close OPS #1691.**

OPS #1691 (`origin=kill_switch_no_playbook`, `reason=reconciliation_escalation`,
`domain=nhl`, `payload={"trip_id": 221}`) is another recurrence of the
well-characterized benign phantom documented in
`docs/runbooks/reconciliation_escalation_phantom.md` and the
`project_reconciliation_escalation_noise` memory. It is the ~10th cluster
recurrence and the 4th for the exact `nhl:kill_switch_no_playbook:reconciliation_escalation`
signature (#1393 → #1381 → #1701 → **#1691**).

## Verification done this session (all against HEAD `51f22e5a`)

| Check | Result |
|---|---|
| trip 221 ↔ test mapping | **Exact.** `tests/unit/learning/test_kill_switch_investigator.py::test_different_domain_not_deduped` (line 254) calls `handle(trip_id=221, payload=_trip_payload(), domain="nhl")` → default `reason=reconciliation_escalation` → no-diff → `_enqueue_gap_ticket`. Byte-for-byte the #1691 payload. |
| #868 test-source seal present | ✓ `tests/unit/learning/conftest.py` autouse fixture no-ops `ResearchQueue.enqueue` (integration exempt). |
| #886 real paper-trip source seal present | ✓ `live_trader.py` ~2475–2505: `paper_mode` branch warns-only, live branch still latches. |
| #861 benign classification present | ✓ `BENIGN_NO_FIX_REASONS` skip on no-diff path (`kill_switch_investigator.py:339`). |
| #862 converter drain present | ✓ `_is_benign_no_route` → `benign_skip` (`scripts/ops_tickets_to_dispatch.py:65,175`). |
| #863 legible render present | ✓ `format_trigger_metric` (`risk/kill_switch.py:122`). |
| All 7 fix commits ancestors of HEAD | ✓ #861/#862/#863/#867/#868/#886/#888. |

## Why it still reached a dispatch session

#1691 is **residue queued before #862's converter-drain merged** — identical to
#1674 (dispatch-43 close-out). The ops→dispatch converter only drains benign
tickets going forward; a ticket already converted to a `dispatch_task` row before
#862 landed still gets routed once. These are self-clearing: each burns one
no-op session, then it's done. #862 drains all future ones before they spawn a
session.

## What this session changed (the only durable gap left)

The triage runbook (`docs/runbooks/reconciliation_escalation_phantom.md`, from
#867) was written while the fix PRs were still **open**, so it told future
sessions "the PRs are OPEN — go get them merged." That stale guidance is what
made #1701 and #1694 spend effort re-auditing merge-readiness. Refreshed it to
**RESOLVED**: merged-PR table with commit hashes, both source vectors sealed
(#868 + #886), decision tree now ends at "confirm trip↔test mapping → close the
OPS_TICKET," and the source-suppression section reflects that #886 landed the
paper-mode guard. No code/test touched — doc-only.

## Operator action

1. **Close OPS_TICKET #1691** (benign phantom, covered in merged `main` — no fix
   needed). Same disposition as #1674.
2. If any sibling residual tickets (#1692–#1700 range, same signature) are still
   queued, they are the same residue — close them; #862 prevents new ones.
3. Nothing to deploy: the fixes are already on `main`/gmk. (If the gmk converter
   daemon predates #862, a restart lets it drain the backlog — but that is the
   standard stale-daemon gotcha, not specific to this ticket.)

## If handed #1692+ with this signature

Don't re-investigate. Read the refreshed runbook — it's RESOLVED in merged
`main`; confirm the trip-id↔test mapping and close the ticket.
