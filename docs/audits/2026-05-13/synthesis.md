# Section Audit: Synthesis (#architect)

**Template:** `src/sibyl/monitoring/static/portal/pages/architect.html`
**Purpose:** Architect / synthesis state — Grafana-embedded panels and synthesizer health
**Sidebar key:** `g x` · sidebar position 9 ("9 · Synthesis" in nav)

The user named this section "Synthesis" — in the codebase it lives under `architect.html`. The Sidebar entry confirms: `<a class="nav-link" data-page="architect" href="#architect"><span>9 · Synthesis</span></a>`.

---

## Panels

The section is heavily Grafana-embedded (per `docs/research/grafana_slack_ops_design.md`). Active panels are not enumerated by the panel-code-map agent (the page is largely iframe-based). Backing services:

- **Daily lessons synthesizer** (`sibyl-lessons-daily-synth.service`) — runs at 10:30 UTC
- **Architect daemon** (`src/sibyl/architect/`) — runs at 5-min cadence, writes `data/architect_heartbeat.json`
- **Synthesis-time digests** — `data/llm_reports/operator_brief_*.md`

| Health concern | Source | Current state |
|---|---|---|
| Synthesizer last run | `sibyl-lessons-daily-synth.service` status | **FAILED 2026-05-13 11:52 UTC** (claude exit 1 + ollama timeout) |
| Architect heartbeat | `data/architect_heartbeat.json` | **FILE DOES NOT EXIST on gmk** |
| Digests in last 7 days | `data/llm_reports/operator_brief_*.md` | **0 (empty)** |

## Code path

- Grafana panel URLs served via `/api/portal/grafana-embeds` (not deeply inspected this pass — see `docs/audits/2026-05-01-grafana-audit.md` for the 21/21-panels-flowing baseline)
- Synthesizer entry: `deploy/claude-routines/14-daily-lessons-synthesis.sh` (the failing one)
- Architect daemon entry: `src/sibyl/architect/heartbeat.py:` plus the architect main loop

## Log emission

| Concern | Status |
|---|---|
| Synthesizer success/failure → audit trail | ✗ (synthesizer output is the digest .md; failures go only to journald) |
| Architect heartbeat → file | ⚠️ — code claims yes; file does not exist on gmk |
| Synthesis events → `sibyl_events` | ✗ (no observed channel) |
| journald visibility | ✓ for failed `sibyl-lessons-daily-synth.service`; ✓ for architect daemon if running |
| Trace-ID | N/A — synthesis is aggregated |

## Gaps specific to Synthesis

1. **The Synthesis page is the home of the autonomous learning loop's observability — and right now both halves of that loop are silently broken.** Synthesizer failed 4 hours ago (TODO #14: claude+ollama chain dead). Architect heartbeat file is missing entirely (TODO #18). The page itself does not currently reflect either failure as an alert; the operator has to know to check `systemctl --user status`.
2. **`data/architect_heartbeat.json` missing on gmk** is the strongest "doc says X, prod says ¬X" discrepancy in the entire audit. Either the architect daemon was never deployed to gmk (timer not enabled), or the writer path drifted vs `src/sibyl/architect/heartbeat.py`. CLAUDE.md does not explicitly claim the architect runs on gmk, but the freshness inventory implies it should.
3. **Synthesizer failure chain is brittle:** the wrapper falls back from claude CLI → ollama qwen2.5:7b. Today both legs failed within the same invocation. The fallback assumption is "one will work" — when both die you get nothing. No tertiary fallback (e.g., emit a "synthesis unavailable, last attempted X" notification).
4. **Empty digests panel reads as "quiet week"** without context. The page does not say "synthesizer last attempt FAILED 2026-05-13 11:52 UTC" — it just shows 0 digests.
5. **Synthesis events do not flow into `sibyl_events`.** Per `project_lessons_flywheel.md`, "weekly synthesizer auto-enqueues HYPOTHESIS tickets" — this is happening (when synthesizer works) into research_queue, but does not also broadcast a `synthesis.completed` event to the PG event bus that the dashboard could subscribe to.

## Recommendations (scoped to Synthesis)

- **R-SYNTH-1 (P0 — operational).** Surface synthesizer service health on this page: green/yellow/red dot reading `systemctl --user status sibyl-lessons-daily-synth.service`. Same for architect daemon if it's supposed to be running. Currently both are silently broken on the section whose entire purpose is to display their output.
- **R-SYNTH-2 (P1).** Add a tertiary fallback or, more importantly, an alarming branch: when both claude and ollama fail, emit a Telegram alert + write a synthesis-failure marker to `data/llm_reports/` so the digests panel can show "synthesis attempted but failed: <reason>" instead of being empty.
- **R-SYNTH-3 (P1).** Diagnose & decide on architect heartbeat: either fix the path drift, or remove the architect-heartbeat freshness expectation from `_DATA_SOURCES`. Today it's a writer-doc mismatch causing operator confusion.
- **R-SYNTH-4 (P2).** Emit `synthesis.completed` / `synthesis.failed` events to `sibyl_events` so the dashboard can panel-subscribe and don't have to file-glob.

## Cross-link

- TODO #14 (lessons-daily-synth fallback chain broken) — the direct cause of today's empty digests panel.
- TODO #18 (architect_heartbeat missing) — the second silent gap on this page.
- `project_lessons_flywheel.md` memory: the 04-26 11-commit session that built this substrate. Today it's degraded but the panels haven't caught up to show that.
