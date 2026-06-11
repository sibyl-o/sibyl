# OPS_TICKET #1701 — reconciliation_escalation phantom (trip 221 / nhl) — `[needs-human]`

**Session:** dispatch-41 (2026-06-11) · **Disposition:** no new code — fixes already written & mergeable; needs a **merge**, not another PR.

## TL;DR for Rich

This is the **8th** OPS_TICKET in a fully-diagnosed phantom cluster, and the **3rd** for the exact `nhl:kill_switch_no_playbook:reconciliation_escalation` signature (#1393 → #1381 → #1701). It is **not a real kill-switch trip** — it is unit-test pollution. Every appropriate fix is already written, **green, mergeable, and CLEAN against `main` right now**. The only thing left is a human merge.

**Action (≈3 merges closes the entire cluster):**

1. **Merge #868** (dispatch-38) — seals the test source (conftest no-ops `ResearchQueue.enqueue` for the learning suite). Test-only, zero prod change, zero file overlap. *Stops new phantom rows from the test path.*
2. **Merge #854** (dispatch-31) — the definitive prod fix (inject `research_queue` port + `find_open_by_payload` idempotent dedup). Currently a **draft** — un-draft to merge. *Stops the prod leak + makes enqueue idempotent.* **Pick #854 over #861 for `kill_switch_investigator.py`** (they conflict with each other — see below); or rebase #861's `BENIGN_NO_FIX_REASONS` on top.
3. **Merge #862** (dispatch-35) — drains the **already-queued** phantom backlog at the converter (benign-skip) so existing rows stop burning dispatch sessions. Neither #854 nor #868 drains in-flight backlog.

#863 (legibility render) and #867 (triage runbook) land independently whenever.

## Merge-readiness audit (2026-06-11, this session — the new fact)

| PR | Branch | Role | State | Mergeable | CI |
|----|--------|------|-------|-----------|-----|
| #854 | dispatch-31 | prod source: hermetic inject + idempotent dedup | OPEN (**draft**) | MERGEABLE / CLEAN | 11 ✓ |
| #861 | dispatch-34 | `BENIGN_NO_FIX_REASONS` classification | OPEN | MERGEABLE / CLEAN | 11 ✓ |
| #862 | dispatch-35 | converter drains benign backlog | OPEN | MERGEABLE / CLEAN | 11 ✓ |
| #863 | dispatch-36 | per-reason value/threshold render (legibility) | OPEN | MERGEABLE / CLEAN | 11 ✓ |
| #867 | dispatch-37 | triage runbook | OPEN | MERGEABLE / CLEAN | 1 ✓ |
| #868 | dispatch-38 | test source: conftest enqueue seal | OPEN | MERGEABLE / CLEAN | 11 ✓ |

All six are **CLEAN against `main` and CI-green**. None is broken, none is blocked on conflicts-with-main. **The bottleneck is review/merge, full stop.** (#854 ⇄ #861 conflict only with *each other*, both editing `kill_switch_investigator.py` — pick one.) The prior cluster handoffs (#881, and the runbook in #867) established "all open, none merged"; this session adds the proof that they are all *ready to merge today*.

## Why #1701 is the test phantom (byte-for-byte)

- **Brief Context line** = `"kill-switch trip had no prior playbook and produced no fix"` — that string is the literal `note` field hard-coded at `kill_switch_investigator.py:766`.
- **The leak (still on `main`):** `_enqueue_gap_ticket` (`kill_switch_investigator.py:754`) news up a bare `ResearchQueue().enqueue("OPS_TICKET", {origin: "kill_switch_no_playbook", trip_id, reason, domain, note})` at line 759 — ignoring any `db`/queue injection.
- **The trigger:** `tests/unit/learning/test_kill_switch_investigator.py::test_different_domain_not_deduped` (line 253) runs `sub.handle(trip_id=221, payload=_trip_payload(), domain="nhl")` with `_trip_payload()` defaulting `reason="reconciliation_escalation"` (line 123) and `llm_response="no diff"` → no diff → empty playbooks → `_enqueue_gap_ticket`.
- On a PG-reachable host the row lands in the live `research_queue`. The documented `CLAUDE.md` test commands `uv run pytest tests/ -o "addopts=" -q` (and the per-module variant) **clear addopts**, dropping the suite's default `--disable-socket`, so the bare-`ResearchQueue()` TCP-writes to the live DB. `ops_tickets_to_dispatch.py` then routes that phantom row into a dispatch task → **this session**.

`trip_id` is **not** a stable cross-env handle — don't look up 221 in `sibyl_events` and conclude anything. The `(origin, reason, domain, note)` tuple is the reliable tell.

## Why it keeps re-firing (mechanism — the second new fact)

The merged converter dedup (`scripts/ops_tickets_to_dispatch.py`, from #858) keys on `domain:origin:reason` but only dedups against **currently-live** dispatch tasks (`_live_signatures` reads `_live_ops_tasks`, statuses `queued/claimed/in_progress`). The moment a sibling session **completes**, its signature leaves the live set, so the **next** identical phantom row re-converts into a fresh task. That is exactly why one signature (`nhl:kill_switch_no_playbook:reconciliation_escalation`) produced three separate dispatch tasks (#1393, #1381, #1701) at three different times.

Consequence: this will **not** self-heal from the converter side. It stops only when (a) the source stops writing phantom rows (#854 + #868) and (b) the existing backlog is drained (#862). A blanket "durable dedup across completed tasks" change to the converter would be the **wrong** fix — it would also suppress legitimately-recurring real gaps whose fix-task already closed — which is why #862's reason-gated drain is the right mechanism, and why no new converter change is warranted here.

## Why no 8th code layer this session

Every production/test locus is already claimed by one of the six open, green PRs:

- `kill_switch_investigator.py` → #854 / #861
- `scripts/ops_tickets_to_dispatch.py` → #862
- `kill_switch.py` render → #863
- `tests/unit/learning/` → #868
- runbook → #867

A new PR would either (a) duplicate a weaker version of an existing fix, or (b) textually conflict with #854/#862/#868 and *increase* the merge friction that is already the sole blocker. The disciplined move — consistent with the dispatch-37 (#867) and dispatch-40 (#881) conclusions — is to **merge, not add**. This session's contribution is the merge-readiness audit + re-fire mechanism above, so the next operator action is unambiguous.

## The one genuinely-uncovered case (not #1701)

OPS_TICKET **#1460 / trip 461 / weather** (dispatch-36) did **not** match any unit test and is most likely a **real** gmk weather-paper recon false-positive on a non-empty book (the empty-book guard at `live_trader.py` ~2459 only resets when `positions==0 AND orders==0`). Source suppression of *real* recon trips is a gated decision for Rich (see #867 runbook: `live_trader.py` ~2442–2535 escalation/empty-book guard + `reconciliation.py` ~519–548 `_check_balance`; safe shape = paper-mode-only relaxation). **#1701 is not this case** — it is the test phantom.

## See also

- **#881** (dispatch-40) — `[needs-human]` handoff for #1694/trip-320; full chain + 6-PR map.
- **#867** (dispatch-37) — `docs/runbooks/reconciliation_escalation_phantom.md` triage runbook (decision tree + gated source-suppression loci).
- Memory: `project_reconciliation_escalation_noise.md`.
