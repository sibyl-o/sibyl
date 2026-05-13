# Section Audit: Alpha (#alpha-health)

**Template:** `src/sibyl/monitoring/static/portal/pages/alpha-health.html`
**Purpose:** Per-domain stagnation scorecard + discovery funnel (scout → hypothesis → tournament → promotion → deprecation)
**Sidebar key:** `g h` · sidebar position α

---

## Panels

| Panel | API endpoint | Backing data | Current state |
|---|---|---|---|
| Stagnation scorecard | `/api/portal/domain-health` | per-domain stagnation score (0–1) + model_id / model_age_days / n_features / n_auto_promotions_7d / n_auto_deprecations_7d / contributors | 2.5 KB — populated |
| Discovery funnel stages | `/api/portal/alpha-funnel` | 7d window count per stage | `{scout: 12, hypothesis: 4, tournament: 1, auto_promotions: 0, auto_deprecations: 0}` |
| Stage-to-stage conversion | `/api/portal/alpha-funnel` (reads `drop_offs{}`) | computed ratios per transition | `scout→hyp: 33%, hyp→tour: 25%, tour→promo: 0%` |

30-second polling on both loaders.

## Code path

- `api_portal_domain_health` (`portal_routes.py:2297`) — try/except → "domain-health load failed"
- `api_portal_alpha_funnel` (`portal_routes.py:2322`) — try/except

## Log emission

| Concern | Status |
|---|---|
| Stagnation score computation logged | not observed (read-time computation) |
| Funnel transitions logged | ✓ — scout findings, hypothesis tickets, tournament runs, promotions, deprecations all write to PG (research_queue, tournament_runs, model_registry events) |
| Trace-ID | N/A — aggregates |

## Gaps specific to Alpha

1. **Tournament-to-promotion conversion is 0% over the last 7 days.** One tournament run produced 0 promotions. The panel shows this honestly but offers no diagnostic — was it (a) tournament finished but candidate failed the gate, (b) candidate is still soaking, (c) gate threshold too tight? Operator has to dig into tournament logs.
2. **Stagnation score is opaque.** A single 0–1 number per domain. No breakdown of *why* a domain is stagnating (model age vs feature stagnation vs anomaly absence). Cross-link to `project_lessons_flywheel.md` — the lessons store has more context.
3. **Funnel does not show drop-off REASONS.** `scout→hypothesis` is 33% — interesting, but what's filtering 8 of 12 scout findings out? No record on this panel.
4. **No real-time alert on funnel stall.** If `tournament_runs` is 0 for >2 weeks (vs current 1 in 7d), that's a flywheel failure, but the panel only shows it; no email/Telegram triggered.

## Recommendations (scoped to Alpha)

- **R-ALPHA-1 (P1).** Stagnation score should expose its components on hover/click (model age, feature age, recent anomaly count, last promotion). Today it's a black-box scalar.
- **R-ALPHA-2 (P2).** Add a "Funnel stalled" alert: if any stage is 0 over a configurable window, emit to webhook. The flywheel project (`project_research_loop.md`) is the load-bearing autonomous infra and its silent breakage would be catastrophic to detect.
- **R-ALPHA-3 (P2).** Drop-off panel: for each transition (e.g. `scout→hypothesis`), show top 3 rejection reasons. Stored in `research_queue.rejected_reason` or equivalent.

## Cross-link

- `project_lessons_flywheel.md` memory: anomaly→ticket→tournament loop. Both halves talk via PG `lessons` table. This panel is the observability surface for that loop's throughput; recommended improvements turn it into a *diagnosis* surface, not just a counter display.
- `project_research_loop.md` memory: the closed-loop research factory on NucBox. The 0-promotion result is consistent with the system being functional but conservative.
