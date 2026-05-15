# Sibyl Complete Pipeline Audit — 2026-05-15

**Scope.** End-to-end ground-truth verification of every seam in Sibyl from data fetch through dashboard. First audit to walk a signal through all 9 pipeline stages for every domain (equities · crypto · weather · economics · NFL · MLB · NHL) in a single document.

**Anchor.** Commit `c0f8ebf` (main, HEAD as of 2026-05-15 10:53 UTC). Branch `claude/pipeline-audit-Ih2OL`. No source-code modifications in this PR — read-only deliverable.

**Prior audits this builds on.**
- `docs/audits/dashboard_2026-05-02/` — dashboard surface (8 workstreams)
- `docs/audits/2026-05-13/` — logging + traceability (post-outage)
- `docs/audits/2026-05-14/` — halt-panel split-brain (PR #87)

This audit does **not** duplicate their findings; it cross-references and reports current state.

## Read order

1. [`00-summary.md`](./00-summary.md) — TL;DR + scoreboard + top fixes
2. [`01-pipeline-trace.md`](./01-pipeline-trace.md) — annotated diagram, per-arrow status
3. [`02-data-layer.md`](./02-data-layer.md) — fetchers, stores, freshness
4. [`03-feature-extraction.md`](./03-feature-extraction.md) — extractors, NaN profile
5. [`04-model-training.md`](./04-model-training.md) — trainers, registry, retrain timers
6. [`05-flywheel.md`](./05-flywheel.md) — settlement→ticket→tournament→shadow loop
7. [`06-festina-equities.md`](./06-festina-equities.md) — value / options / futures sub-streams
8. [`07-domains.md`](./07-domains.md) — per-domain status against ADR-004 §7 promotion gate
9. [`08-dashboard.md`](./08-dashboard.md) — sibyl.oldham.io panel-by-panel truthfulness
10. [`09-openclaw-chatops.md`](./09-openclaw-chatops.md) — OpenClaw value-add audit
11. [`10-claude-routines.md`](./10-claude-routines.md) — 23 routines, KEEP/TUNE/RETIRE
12. [`11-worktrees-prs.md`](./11-worktrees-prs.md) — PR triage (7 open) + branch hygiene
13. [`12-followups.md`](./12-followups.md) — Phase B punch list, sized

## Snapshots

`snapshots/` carries the raw evidence each finding is built from:

| File | Provenance |
|---|---|
| `audit_pipeline_run.json` | `uv run sibyl audit pipeline --json --no-fail-on-block-deploy --no-write-lessons` (28 findings) |
| `git_state.txt` | `git rev-parse HEAD` + `git status -s` + `git worktree list` + `git log --oneline -20` |
| `timers_list.txt` | `deploy/systemd/*.timer` (88) + `deploy/systemd-user/*.timer` (29) |
| `open_prs.json` | `mcp__github__list_pull_requests` snapshot at 2026-05-15 10:55 UTC |
| `registry_snapshot.json` | `models/registry.json` summary (production / shadow) |
| `feature_counts.txt` | per-domain extractor file inventory |
| `feature_counts_actual.txt` | per-domain `feature_names()` location + heuristic key count |

## Severity legend (mirrors `sibyl.auditing.framework.Severity`)

- **BLOCK_DEPLOY** — broken seam that would let a regression ship. Operator action required.
- **WARN** — drift between code and doc / hidden footgun. Schedule a fix.
- **INFO** — context for the operator; no action required.
- **OK** — verified wired end-to-end, no action.

## Scoreboard at a glance

See `00-summary.md` § "Stage scoreboard" for the 7-domain × 9-stage grid.
