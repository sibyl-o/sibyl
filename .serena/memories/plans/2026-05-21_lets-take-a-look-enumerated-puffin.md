# CI/CD Dashboard Redesign — Portal page + per-job drill-down

## Context

The `/cicd` page on `sibyl.oldham.io` is the operator's window into the 8-runner self-hosted GitHub Actions pool on gmk. As CI/CD usage has grown, the page has become unreadable at a glance:

- **Status is buried.** The `Status` column is a small text chip, not a column-0 glyph, so the table reads as a wall of grey rows. The single most important signal — "is CI green right now?" — requires scanning each row.
- **The `LAST RUN` tile lies by omission.** When the most-recent run is a Dependabot dependency PR that was `skipped`, the headline reads "Last run: skipped" and tells the operator nothing about whether `main` is green.
- **The `RUNNER STATE` tile is hardcoded to a single runner** (`gh-runner-2.service`) even though `/api/portal/runners` already exposes all 8. If runners 2–8 are healthy but 1 is idle, the tile shows red incorrectly.
- **Missing run metadata.** No actor, no duration, no `#run_number`, no commit subject — all standard on github.com/<repo>/actions and all available from `gh run list --json`.
- **No drill-down.** Failed rows give you a `databaseId` link to github.com; investigating any failure means leaving the portal.
- **No insight signal.** No per-workflow sparkline or success rate; you can't tell at a glance whether `Test` is flaky on `dependabot/*` PRs vs reliably failing.

The redesign keeps the page in the portal (no new docker containers, no Grafana dependency — Phase L.14 already removed those iframes once for being empty on day 1) and lifts the highest-signal patterns from `github.com/<repo>/actions`, `gh-dash`, and Vercel's deployment view into the existing dense-table aesthetic.

## Approach

Two-layer change:

1. **Backend (`portal_routes.py`)** — extend the existing `/api/portal/cicd` payload with the missing `gh` JSON fields and add a new `/api/portal/cicd/run/{id}` endpoint that returns job-tree + failed-step log excerpts for the drill-down modal. Compute sparkline + p95 server-side from a wider 100-run window.
2. **Frontend (`cicd.html`)** — rewrite the page around three primitives: an 8-cell runner grid (replaces the single hardcoded tile), a glyph-column dense table with sparkline + actor + duration + commit subject + inline failed-step excerpt, and a click-to-drill modal showing the job tree.

No new dependencies. No Grafana. Stays at `sibyl.oldham.io/cicd`.

## Files to modify

| File | Why |
|---|---|
| `src/sibyl/monitoring/portal_routes.py` (~line 751 `_read_cicd_payload`, ~line 1850 `/api/portal/cicd` route, ~line 2486 `/api/portal/runners` route) | Extend `gh run list --json` fields. Add `/api/portal/cicd/run/{id}` endpoint. Add `/api/portal/cicd/sparklines` payload (or fold into main route). Stop hardcoding `gh-runner-2`. |
| `src/sibyl/monitoring/static/portal/pages/cicd.html` | Full rewrite of the page below the `<div class="page-title">`. Reuses `W.StatCard`, `W.DenseTable` widgets from the existing portal library; adds a small modal pattern (already used elsewhere — check `audit.html`). |
| `src/sibyl/monitoring/static/portal/portal.css` (if drill-modal CSS isn't already shared) | Add `.cicd-glyph`, `.cicd-runner-grid`, `.cicd-sparkline`, `.cicd-fail-excerpt` styles. |
| `tests/unit/monitoring/test_portal_routes_cicd.py` (new or extend existing) | Cover new `/run/{id}` route, sparkline math, and runner-grid wiring. |

## Backend changes

### 1. Extend `gh run list` fields (one-line change)

In `_read_cicd_payload` (`portal_routes.py:782`), extend the `--json` argument from:

```
status,conclusion,name,displayTitle,databaseId,createdAt,headBranch,event,headSha
```

to:

```
status,conclusion,name,displayTitle,databaseId,createdAt,updatedAt,headBranch,event,headSha,number,workflowName,workflowDatabaseId,attempt,startedAt
```

Bump `--limit` from `20` to `100` (only matters server-side for the sparkline window; the table still slices `[:20]`). The `gh` call is already cached for 30s — no extra cost.

Compute per-row `durationMs = updatedAt - startedAt` (or `createdAt` as fallback) server-side and emit it. Note: `gh run list` does not return `actor`; fall back to parsing `displayTitle` for the PR author, or omit the column (the research agent noted this is a common gap). Cleaner option: a second `gh api /repos/{owner}/{repo}/actions/runs?per_page=100` call which includes `actor.login` — same caching, ~300ms.

### 2. Build sparkline + p95 server-side

In `_read_cicd_payload`, after fetching the 100-run window:

```python
# Group by workflowName, take last 10 per group, emit conclusion sequence + durations
from collections import defaultdict
by_wf: dict[str, list[dict]] = defaultdict(list)
for r in payload["recent_runs"]:
    by_wf[r["workflowName"]].append(r)
payload["workflow_stats"] = [
    {
        "name": wf,
        "recent_conclusions": [x.get("conclusion") for x in runs[:10]],
        "duration_p95_ms": _p95([x["durationMs"] for x in runs if x.get("durationMs")]),
        "success_rate_24h": _success_rate(runs, hours=24),
    }
    for wf, runs in by_wf.items()
]
```

Frontend reads this directly — no extra round-trip.

### 3. Per-runner grid: use `/api/portal/runners` instead of hardcoded systemd query

The `/api/portal/runners` endpoint (`portal_routes.py:2486`) already returns `{runners: [{name, active, failed, since}], active_count, total}` fed by `runner_liveness.sh` every 5min. The current cicd page ignores it and runs its own hardcoded `systemctl show actions.runner.raold-sibyl.gmk-nucbox.service`.

Change: fold the `/api/portal/runners` call into `_read_cicd_payload` (one extra async call, parallel via `asyncio.gather` with the `gh` call), exposed as `payload["runner_pool"]`. Delete the hardcoded systemd block (lines 808–872) or keep it as a fallback for the case where `runner_liveness.sh` hasn't run yet.

### 4. New endpoint: `GET /api/portal/cicd/run/{id}`

For the drill-down modal. Implementation:

```python
@router.get("/api/portal/cicd/run/{run_id}")
async def get_cicd_run(run_id: int) -> dict:
    # 1. gh run view <id> --json jobs,conclusion,status,headBranch,headSha,displayTitle
    # 2. For each failed job, gh run view <id> --log-failed | head -40 (tail of failed step)
    # Cache 60s per run_id.
```

Returns:

```json
{
  "id": 1234567,
  "name": "Test",
  "displayTitle": "chore: bump scikit-learn",
  "conclusion": "failure",
  "jobs": [
    {"name": "unit (3.11)", "status": "completed", "conclusion": "success", "duration_ms": 84000},
    {"name": "integration (3.11)", "status": "completed", "conclusion": "failure", "duration_ms": 131000,
     "failed_step": "Run pytest",
     "failed_excerpt": [
       "tests/integration/cli/test_freshness.py::test_freshness_panel_returns_rows FAILED",
       "AssertionError: expected 17 rows, got 0"
     ]
    }
  ]
}
```

Existing pattern to reuse: subprocess + `asyncio.wait_for(timeout=5.0)` + `_CICD_CACHE.set/get`, exactly mirroring `_read_cicd_payload`.

## Frontend changes (`cicd.html`)

Replace the current template body. New layout (matching the preview the user picked):

```
┌── Page title ─────────────────────────────────────────┐
│ Stat strip: GREEN?  RUNS/24h  FAILS/24h  POOL 8/8     │
│  (4 tiles — drop HOST·PATH, fold runner state into    │
│   POOL tile and 8-cell grid below)                    │
├───────────────────────────────────────────────────────┤
│ 8-cell runner grid           │ Workflow sparklines    │
│  ● ● ● ● ● ● ● ●             │ CI       ▁▂▁▂▂▃▄▂▁▁    │
│  1 2 3 4 5 6 7 8             │ Test     ▁▁▁▂▁▁▁▁▁▁    │
│  (color = busy/idle/down,    │ Notify   ▁▁▁▁▁▁▁▁▁▁    │
│   hover = "running CI#1820") │ CI Fail  ▂▁▂▁▁▁▁▁▁▁    │
├───────────────────────────────────────────────────────┤
│ Recent runs (glyph col + 7 cols)                       │
│  ✓  3m  CI #1820  fix(equ)…   main   raold  42s       │
│  ✗  4m  Test #1819 chore: bump scikit  dep…  2m11s    │
│     └─ FAILED tests/integration/cli/test_freshness.py │
│        AssertionError: expected 17 rows, got 0        │
│  ●  5m  CI Fail Dispatcher #818  (rerun)  main        │
│  ◌  6m  Test #1817  queued · waiting for runner-3     │
└───────────────────────────────────────────────────────┘
```

### Glyph map (column 0, fixed-width monospace)

```
●  in_progress   amber (warn)
◌  queued        dim grey (muted)
✓  success       cyan/green (pos)
✗  failure       red (neg)
⊘  cancelled     dim grey (muted)
↻  re-run        magenta
–  skipped       dim grey, dimmer
```

Reuse the existing `.pos / .neg / .warn / .muted` classes from `portal.css`; just wrap each glyph in the right class.

### Stat strip tiles (4, was 5)

| Tile | Value | Class |
|---|---|---|
| `main green?` | latest non-skipped run's conclusion on `main`, e.g. `✓ green` or `✗ red on Test #1819` | `pos` / `neg` |
| `runs (24h)` | count | `muted` |
| `fails (24h)` | count | `pos` if 0, else `warn` < 3, else `neg` |
| `runner pool` | `7/8 idle · 1 busy` (or `6/8 active · 2 dead`) | `pos` / `warn` / `neg` |

Drop the `HOST·PATH` tile (`gmk-nucbox · /home/sibyl/gh-runner/`) — never changes, takes a quarter of the screen. Move it to a small footer note.

The `main green?` tile fixes the "last run = skipped" misdirection: filter for `event != "schedule"` and `headBranch == "main"` and `conclusion != "skipped"` before picking the headline run.

### Runner grid widget

8-cell horizontal strip. Each cell:

```html
<div class="runner-cell ${color}" title="runner-N · busy · CI #1820 (3m)">
  <span class="glyph">●</span><span class="num">N</span>
</div>
```

Color: green when active+idle, amber when busy, red when failed/inactive. Pull from `payload.runner_pool.runners[]`. Match the "running" attribution by cross-referencing `gh run list`'s `in_progress` rows but that requires `gh api /repos/{}/{}/actions/runs/{}/jobs` per in-flight run — defer to drill-down; for now hover just shows runner name + active state.

### Workflow sparklines panel

Right-rail next to the runner grid. One row per workflow seen in last 100 runs:

```
CI         ▁▂▁▂▂▃▄▂▁▁  p95 4m12s   24h: 18/18 ✓
Test       ▁▁▁▂▁▁▁▁▁▁  p95 22s     24h: 11/12 ✓
Notify red ▁▁▁▁▁▁▁▁▁▁  p95 4s      24h:  6/6  ✓
```

Sparkline = unicode block characters `▁▂▃▄▅▆▇█` mapped from durations, colored cyan, with red dots for failures. Pure HTML/CSS, no JS chart library.

### Recent-runs table

Reuse `W.DenseTable.render()` but with 8 columns:

| # | Column | Source |
|---|---|---|
| 0 | glyph | computed from `status`/`conclusion` |
| 1 | when | `relTime(createdAt)` (existing) |
| 2 | workflow `#number` | `${r.name} #${r.number}` |
| 3 | title (truncated 50ch) | `displayTitle` |
| 4 | branch | `headBranch` with `dependabot/` dim-styled |
| 5 | actor | from `gh api .../runs` (new fetch) or omit |
| 6 | duration | `durationMs` formatted, or `running 2m12s` if in-flight |
| 7 | link | small `↗` to github.com (existing `databaseId` link) |

Failed rows get a second sub-row rendered inline (rowspan or `<tr class="fail-excerpt"><td colspan=8>`) showing the first 1–2 lines from the cached `/api/portal/cicd/run/{id}` payload. Lazy-load on table render — fetch only for the failed rows visible.

### Drill-down modal

Click any row → modal opens with:

- Run header: workflow, title, commit SHA (link), branch, conclusion, duration
- Job tree: one row per job, indented; each shows status glyph + name + duration + runner label
- For each failed job: collapsible "failed step" panel with the 30-line tail of `gh run view <id> --log-failed`
- Footer actions: `↗ Open in GitHub` (existing link), `↻ Re-run failed jobs` (POSTs to a new `/api/portal/cicd/run/{id}/rerun-failed` endpoint that shells `gh run rerun <id> --failed`)

Reuse whatever modal CSS the audit page uses (verify by reading `audit.html` during implementation — don't invent new modal CSS).

## Verification

End-to-end on gmk:

1. **Backend smoke**: `curl https://sibyl.oldham.io/api/portal/cicd | jq '.workflow_stats, .runner_pool.active_count, .recent_runs[0] | {number, durationMs, actor}'` — confirm new fields populated.
2. **Drill endpoint**: pick a recent failure ID from the page, `curl .../api/portal/cicd/run/<id> | jq '.jobs[] | select(.conclusion=="failure") | .failed_excerpt'` — confirm failed-step excerpt returns 2–30 lines of log.
3. **Visual**: load `https://sibyl.oldham.io/cicd`. Confirm:
   - 4-tile stat strip with `main green?` showing actual main status (not "skipped")
   - 8-cell runner grid matches `systemctl --user list-units 'gh-runner-*'` on gmk
   - Glyph col is the first column, color-coded
   - Failed rows show inline excerpt under them
   - Sparklines render with `▁▂▃…` unicode + reasonable p95 values
   - Click a failed row → modal opens with job tree + failed-step log
4. **Regression**: force a Dependabot run (or wait for one); confirm "Last run: skipped" no longer dominates the stat strip.
5. **Unit tests**: `uv run pytest tests/unit/monitoring/test_portal_routes_cicd.py -v` — cover sparkline math (empty workflow_stats handled, p95 with <5 samples, missing durations), `/run/{id}` cache hit, runner-pool fallback when `/api/portal/runners` returns empty.
6. **Lint**: `ruff check src/sibyl/monitoring/portal_routes.py && ruff format src/sibyl/monitoring/portal_routes.py --check` (per the burned-three-CI-cycles lesson in MEMORY.md).

## Out of scope (explicit non-goals)

- **Grafana exporter** (`cpanato/github_actions_exporter`). Phase L.14 already deleted Grafana iframes from this page for being empty on day 1; re-introducing them is a separate decision (paired with installing the exporter, adding a Prometheus job, and importing a dashboard JSON). Revisit if/when the portal page's 24h window isn't enough and 30-day trends become load-bearing.
- **Keyboard nav (`j/k/enter/r/c/filter`)** on the runs table. User explicitly didn't pick this — the existing `g d` page nav stays; intra-page nav stays mouse-driven.
- **Per-runner job affinity in the runner grid hover**. Requires an extra `gh api /repos/{}/{}/actions/runs/{}/jobs` per in-flight run; defer to the drill-down modal where the cost is paid once on demand.
- **URL-stateful filters** (`?status=failure&actor=raold`). Nice-to-have, defer.
- **Insights tab** (success rate over weeks/months). Defer — sparklines + 24h rate on the front page cover the daily-operator need.
