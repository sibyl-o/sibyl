# OPS_TICKET #1694 — reconciliation_escalation / trip 320 / crypto — investigation handoff

**Date:** 2026-06-11  **Session:** dispatch-40  **Disposition:** `[needs-human]` — no new code change is the right fix; the root cause is already fixed in six open PRs that need consolidation + merge, not a seventh layer.

## Conclusion (TL;DR)

OPS_TICKET #1694 is a **test-pollution phantom**, not a real kill-switch incident. The `trip_id=320` / `domain=crypto` / `reason=reconciliation_escalation` / `origin=kill_switch_no_playbook` payload is **byte-for-byte** the row written by a *unit test* —
`tests/unit/learning/test_kill_switch_investigator.py::test_packet_response_and_prompt_files_written` — when it runs against a reachable Postgres. The ticket's `note` field ("kill-switch trip had no prior playbook and produced no fix") is the literal string hard-coded in `_enqueue_gap_ticket`.

This is the **7th** recurrence of the well-characterized `reconciliation_escalation` phantom (prior: trips 301, 440, 221, 461). The production root cause is understood and **already fixed across six open PRs (#854, #861, #862, #863, #867, #868) — none merged to `main`.** A fresh `main` checkout (like this session's) still has the raw flood behavior. The correct action is to **land the existing fixes**, not add a conflicting/redundant 7th.

See also the (unmerged, on PR #867) triage runbook `docs/runbooks/reconciliation_escalation_phantom.md`, and home-memory `project_reconciliation_escalation_noise.md`.

## Root cause — the confirmed causal chain

| # | Step | Evidence |
|---|---|---|
| 1 | A unit test calls `sub.handle(trip_id=320, payload=_trip_payload(), domain="crypto")` | `test_kill_switch_investigator.py:355` (`test_packet_response_and_prompt_files_written`) |
| 2 | `_trip_payload()` defaults `reason="reconciliation_escalation"`, `value=3.0`, `threshold=3.0` | `test_kill_switch_investigator.py:121-140` — matches #1694's payload + the "300%/300%" render (value==threshold==3) |
| 3 | `reason ∈ CRITICAL_REASONS`, so `handle()` does **not** filter it | `kill_switch_investigator.py:104` |
| 4 | LLM response is `"root cause: foo\n"` (no ` ```diff ` block) → `_extract_unified_diff` returns `None` → no-diff branch | `kill_switch_investigator.py:294-301` |
| 5 | `if not playbooks:` (empty store in unit tests) → `_enqueue_gap_ticket(trip_id=320, reason="reconciliation_escalation", domain="crypto")` | `kill_switch_investigator.py:301` |
| 6 | **The bug:** `_enqueue_gap_ticket` news up a **bare `ResearchQueue()`**, whose `__init__` calls `get_db()` — bypassing the subscriber's injected `self._db` and the documented `db=None` opt-out that `_resolve_db()` honors everywhere else | `kill_switch_investigator.py:759`, `research/queue.py:116`, contrast `_resolve_db` at `kill_switch_investigator.py:527-543` |
| 7 | It writes `OPS_TICKET {origin:"kill_switch_no_playbook", trip_id:320, reason:"reconciliation_escalation", domain:"crypto", note:"kill-switch trip had no prior playbook and produced no fix"}` → this **is** #1694 | `kill_switch_investigator.py:759-768` |
| 8 | The converter (`scripts/ops_tickets_to_dispatch.py`) routes the OPS_TICKET into the dispatch queue → this session spawns on a guaranteed no-op | — |

**The invariant bug (step 6):** `_enqueue_gap_ticket` violates the subscriber's hermeticity contract. The constructor documents `db=None` as "explicit opt-out → no PG lookup attempted" (`kill_switch_investigator.py:201-203`) and the test helper injects exactly that (`test_kill_switch_investigator.py:115`). Every other DB access goes through `_resolve_db()`, which honors the opt-out. `_enqueue_gap_ticket` is the one path that goes around it.

### Why `--disable-socket` doesn't always stop the write

The unit suite runs with `--disable-socket --allow-unix-socket` (pyproject `addopts`). The write still lands whenever the learning suite runs **against a reachable PG without TCP socket-blocking**, via either route:

- **(confirmed) addopts cleared** — the documented test commands `uv run pytest tests/ -o "addopts=" -q` (all tests) and `uv run pytest tests/unit/learning/ -o "addopts=" -q` (module) in `CLAUDE.md` drop `--disable-socket` entirely, so the bare `ResearchQueue().enqueue()` TCP-writes to the live `research_queue`.
- **(secondary) unix-socket PG** — `--allow-unix-socket` permits a libpq connection over a unix-domain socket (empty/socket-dir `DB_HOST`) even under default addopts.

The fix does not depend on resolving which route fired — both #854 and #868 neutralize the write regardless of socket policy.

## Fix status — six open PRs, none merged

| PR | Branch | Layer | Files | Independent? |
|---|---|---|---|---|
| **#854** | dispatch-31 | **Production root fix.** Inject `research_queue` port + `_resolve_research_queue()` honoring `research_queue=None`; `_enqueue_gap_ticket` becomes hermetic **and** idempotent (dedup open tickets via new `ResearchQueue.find_open_by_payload`). | `kill_switch_investigator.py`, `research/queue.py`, `test_kill_switch_investigator.py` | **conflicts with #861** |
| #861 | dispatch-34 | Classification: `BENIGN_NO_FIX_REASONS={"reconciliation_escalation"}` skips the gap-ticket enqueue for benign reasons. | `kill_switch_investigator.py`, `test_kill_switch_investigator.py` | **conflicts with #854** |
| #862 | dispatch-35 | Converter drains benign `kill_switch_no_playbook` tickets instead of routing → clears the queued backlog, stops future dispatch sessions. | `scripts/ops_tickets_to_dispatch.py` | yes |
| #863 | dispatch-36 | Surfacing: `format_trigger_metric` renders value/threshold per-reason (kills the misleading "300%/300%"). | `risk/kill_switch.py` | yes |
| #867 | dispatch-37 | Triage runbook for this phantom. | `docs/runbooks/reconciliation_escalation_phantom.md` | yes |
| **#868** | dispatch-38 | **Test-side root fix.** Autouse fixture no-ops `ResearchQueue.enqueue` for the learning unit suite → stops the pollution at the source. | `tests/unit/learning/conftest.py` | yes |

## Recommended action for the human reviewer

1. **Land #854 + #868.** Together they fully close the phantom: #854 stops the production write **and** dedups; #868 stops the unit-test pollution that creates these tickets. Both are low-risk; #868 is test-only (no sign-off needed).
2. **Pick #854 *or* #861** for `kill_switch_investigator.py` — they edit the same file and conflict. #854 is the more complete fix (it addresses the `db=None` leak *and* the duplicate flood; #861 only classification-skips benign reasons). If both behaviors are wanted, rebase #861 onto #854.
3. **#862, #863, #867 are mutually independent** and can each merge: #862 drains the existing backlog + stops routing, #863 makes future trips legible, #867 documents triage.
4. **Source suppression of the *real* (non-test) trip** — the genuine gmk paper-book `reconciliation_escalation` false-positive on a non-empty book (e.g. trip 461/weather) — is unchanged and remains **Rich's call** per the ADR boundary. Candidate locus: paper-mode-only relaxation of the empty-book escalation guard (`live_trader.py` escalation/empty-book reset; `reconciliation.py::_check_balance`). Not in scope for any of the six PRs.

## Why this session adds no 7th code layer

Every relevant locus is already claimed by one of the six PRs, and the correctly-scoped test seal already exists:

- **Production** (`kill_switch_investigator.py`, `research/queue.py`): owned by #854/#861. A 7th edit duplicates #854 and conflicts.
- **Test seal**: #868 scopes the `ResearchQueue.enqueue` no-op to `tests/unit/learning/conftest.py` — exactly right, because *every* `KillSwitchInvestigatorSubscriber`-driving unit test lives in the learning suite (the converter tests in `tests/unit/scripts/` use a `_FakeResearchQueue`, and research-queue's own tests never use the `kill_switch_no_playbook` origin). A root-`tests/conftest.py` version would add an eager `sibyl.research.queue` import for all ~22K unit tests for **zero** marginal coverage.
- **Converter / surfacing / runbook**: owned by #862 / #863 / #867.
- **`db.py` / `pyproject` addopts / `ResearchQueue.__init__`** would be the only unclaimed loci, but a fix there (refuse real PG in test mode; drop `--allow-unix-socket`) is broad and risky — not the "minimal, scoped" change the dispatch task asks for, and it would surface latent failures across unrelated suites.

Net: the engineering is done and sitting in review; the blocker is merge/consolidation, which is a human decision.
