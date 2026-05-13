# Section Audit: Models (#models)

**Template:** `src/sibyl/monitoring/static/portal/pages/models.html`
**Purpose:** Model registry view — production / shadow / experimental / deprecated status
**Sidebar key:** `g m` · sidebar position 4

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stat strip (Total / Production / Shadow / Oldest) | `/api/models` | `models/registry.json` | 38.3 KB response |
| Model registry table | `/api/models` | same | populated; client-side filter chips by status (`all` / `production` / `shadow` / `experimental` / `deprecated`) |

## Code path

- `get_models` (`ops_dashboard.py:2240`) — try/except + defensive null checks; reads JSON registry from disk

Registry backend is JSON-file unless `SIBYL_REGISTRY_BACKEND=pg` is set. On gmk the backend is JSON (per CLAUDE.md convention).

## Log emission

| Concern | Status |
|---|---|
| Model promotion logs | ⚠️ — alpha funnel shows 0 auto-promotions / 0 auto-deprecations in last 7 days; promotions ARE logged when they occur but no events in window |
| Model deprecation logs | ⚠️ — same |
| Registry reads | silent (mtime-cached) |
| Trace-ID | N/A — registry reads are infrastructure, not signal-scoped |

## Gaps specific to Models

1. **Model age display vs registry health.** The stat strip surfaces "oldest model" but does not flag *stale shadows* — a shadow model whose `trained_at` is older than its soak window should be either promoted, deprecated, or refreshed. The panel doesn't catch shadow models that have been "soaking" indefinitely.
2. **No trace from model_id to recent inferences.** The Models page shows a model exists; it doesn't link to "show me the last 100 signals this model produced" (which would join model_id ↔ trace_ids in `trades.jsonl`). The data is there; the navigation is not.
3. **Registry write path is invisible.** When a model is trained or promoted (e.g., `v9_20260510_fmpfix` two days ago per MEMORY.md), the registry.json updates atomically but there's no `OPERATOR_OVERRIDE`-equivalent event surfacing this. Auditing "what models changed in the last week" requires `git log` on registry.json or external tracking.
4. **`registry.json` is JSON-file backed in prod.** Per CLAUDE.md the system supports PG-backed (`SIBYL_REGISTRY_BACKEND=pg`) but prod uses JSON. JSON registry has no built-in audit log of changes.

## Recommendations (scoped to Models)

- **R-MODEL-1 (P2).** Flag shadow models past their declared soak window (e.g., v8c 4-week soak per ADR). Either auto-deprecate or surface a "review needed" badge.
- **R-MODEL-2 (P2).** Click-through from a model row to `sibyl logs trace --model <model_id> --limit 100` — requires trace_id to be enriched with model_id in `trades.jsonl` (it isn't today; signal events have `model_prob` and `strategy` but not `model_id`).
- **R-MODEL-3 (P2).** Add a "Registry change log" panel reading either `git log -- models/registry.json` or (cleaner) `sibyl_events` `channel=model_registry`. Requires emitting registry-change events on promote/deprecate.

## Cross-link

- Alpha funnel on `alpha-health.md` shows 0 auto-promotions, 0 auto-deprecations in 7d — confirms quiet period on this section. When tournament activity picks up, these recommendations become more load-bearing.
