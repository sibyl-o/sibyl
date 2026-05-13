# Section Audit: ChatOps (#chatops)

**Template:** `src/sibyl/monitoring/static/portal/pages/chatops.html`
**Purpose:** Approval queue + intake (voice/photo) + scrapers + digests + cross-side lessons
**Sidebar key:** `g c` · sidebar position 7

A 4-pane "Bloomberg" layout backed by a PG-LISTEN/NOTIFY-driven action queue. Most actuating dashboard actions flow through this substrate.

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stat strip | aggregates `actions?status=pending`, `actions?status=recent`, `intake/voice?days=7`, `intake/photo?days=7` | SQLite actions DB + intake JSONLs | mostly empty (no pending) |
| Pending approvals table | `/api/portal/chatops/actions?status=pending&limit=100` | SQLite `chatops/actions.db` | 0 pending |
| Last 24h verdict breakdown | `/api/portal/chatops/actions?status=recent&limit=200` | same | populated if recent activity |
| Recent verdicts | `/api/portal/chatops/actions?status=recent&limit=50` | same | populated |
| Intake voice / photo | `/api/portal/chatops/intake/voice?days=7&limit=20`, `/api/portal/chatops/intake/photo?days=7&limit=20` | `data/chatops/intake_{voice,photo}_*.jsonl` | populated |
| Scraper catalog | `/api/portal/chatops/scrapers` | OpenClaw scraper metadata | **1 scraper (`sec_8k_recent`), `last_run_ts=null`, `output_count=0`** |
| Recent digests | `/api/portal/chatops/digests?days=7` | `data/llm_reports/operator_brief_*.md` | **empty (0 digests in 7d)** |
| Auto-actions (7d) | `/api/audit-trail?event_type=OPERATOR_OVERRIDE&limit=200` filtered client-side for `actor=auto:*` | same audit trail | depends on synthesizer activity |
| Cross-side lessons (7d) | `/api/portal/lessons?days=7&limit=500` | PG `lessons` table (mac↔gmk knowledge store) | populated |

## Code path

- `api_portal_chatops_actions` (`portal_routes.py:2377`) — try/except → `{"actions": []}`
- `api_portal_chatops_action_resolve` (`portal_routes.py:2420`) — try/except → `_safe_error(exc)` + `{ok: bool}`
- `api_portal_chatops_intake_voice/photo` (`portal_routes.py:2475, 2488`) — try/except, soft-fail
- `api_portal_chatops_scrapers` (`portal_routes.py:2501`) — try/except
- `api_portal_chatops_digests` (`portal_routes.py:2717`) — try/except, file-glob on `data/llm_reports/`
- `api_portal_lessons` (`portal_routes.py:3250`) — try/except, reads lessons JSONL

## Log emission

| Concern | Status |
|---|---|
| Approval-resolve action writes to audit trail | ✓ (becomes an `OPERATOR_OVERRIDE` event with `actor=user@…`) |
| Auto-actions (synthesizer outputs) write to audit trail | ✓ (with `actor=auto:*`) |
| Trace-ID on actions | ✗ — same as Strategies; actuating actions are not trace_id-bound |
| Cross-process via PG | ✓ — chat_actions uses PG LISTEN/NOTIFY for fan-out |

## Gaps specific to ChatOps

1. **`sec_8k_recent` scraper exists in the catalog but has never run** (`last_run_ts=null, output_count=0`). Either the scraper unit is failing silently or the scraper was registered without an enabling timer. Neither case surfaces on this page beyond a null-valued cell. TODO #18-adjacent.
2. **0 digests in 7 days** — but the daily lessons synthesizer (`sibyl-lessons-daily-synth.service`) **is currently failing** (TODO #14). The empty digests panel is a *symptom* of an upstream broken unit, not a "quiet period."
3. **Auto-actions panel depends on audit-trail filter for `auto:*` actors.** Since the audit trail only has OPERATOR_OVERRIDE rows (and currently most are real operators), the auto-actions panel is effectively a stream of synthesizer-emitted overrides. When synthesizer is down (today), the panel is empty.
4. **Chat_actions PG queue uses LISTEN/NOTIFY** — cross-process delivery works. But the queue's events do NOT flow into `sibyl_events`. So a third event store (chat_actions table) exists alongside `sibyl_events` and `trading_audit.jsonl`. The Audit page won't show chat action history.
5. **Cross-side lessons read from `data/lessons.jsonl` AND a PG `lessons` table.** Two writers (mac sessions + gmk routines) into one logical store. Schema reconciliation hygiene appears solid per `project_lessons_flywheel.md` memory, but the dashboard panel reads from PG only — JSONL-only entries could be missing if the writer is mid-flush.

## Recommendations (scoped to ChatOps)

- **R-CHAT-1 (P1).** Surface scraper health: per-scraper "last run", "last output count", "last error" with a red badge if `last_run_ts` is older than the scraper's declared cadence. The single-scraper null state would have rung a bell.
- **R-CHAT-2 (P1).** Surface digest-pipeline health: if `sibyl-lessons-daily-synth.service` is in `failed` state, show that on the page alongside the empty digests panel. Otherwise the "0 digests" reads as quiet, not broken.
- **R-CHAT-3 (P2).** Decide whether chat_actions belongs in `sibyl_events` (cross-process broadcast) or stays in its own table. Currently three event stores → developers need a mental map.
- **R-CHAT-4 (P2).** When a `chat_actions` resolve is `auto:*`, mirror it into the audit trail's `context` with the originating ticket ID or trace_id so the audit page can show "this auto-resolution traces to anomaly X."

## Cross-link

- Synthesizer failure (TODO #14) directly causes the empty Digests + Auto-actions panels on this page.
- The empty scraper (`sec_8k_recent`) is part of the SEC-8K ingest tier wired in the 2026-05-09/10 ADR-004 fan-out (per `project_adr004_wiring_2026-05-10.md` memory).
