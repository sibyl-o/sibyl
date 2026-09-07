# Runtime Sweep — additional breakage beyond the 4 Grafana panels

Probed against gmk live dashboard (127.0.0.1:8271) on 2026-05-02 with both `X-API-Key` + `Authorization: Bearer` headers (the dashboard runs two stacked auth layers — a single-key probe gets 401 from the legacy Bearer middleware).

## API endpoints

All return HTTP 200 with the expected top-level shape EXCEPT one. Times all <60ms except a few first-cache-miss outliers (festina 346ms, halts/active 497ms, equities/perf 135ms — all acceptable).

| Path | Status | Time | Top keys / issue |
|---|---|---|---|
| /api/portal/halts/active | 200 | 497ms | count, halts |
| /api/portal/festina/details | 200 | 346ms | latest, staleness, composite_trend (empty by design), source_stats (empty), top_holds, top_movers, configured_weights |
| /api/portal/worklist | 200 | 119ms | items, n_high, n_items |
| **/api/portal/hover-card?type=ticker&id=AAPL** | **404** | 2ms | `{"detail":"ticker not found: AAPL"}` — also MSFT/GOOGL/NVDA/TSLA/SPY all 404 |
| /api/portal/hover-card?type=domain | 422 | — | regex pattern only allows `strategy`/`model`/`ticker`/`contract` (no `domain`) |
| /api/portal/recommendations | 200 | 2ms | count=36, full payload |
| /api/portal/risk-gates | 200 | 1ms | layers |
| /api/portal/chatops/* (5 paths) | 200 | 1-6ms | all fine; pending=0, recent has 33KB |
| /api/portal/lessons?days=7 | 200 | 5ms | count, lessons (114KB) |
| /api/portal/alpha-funnel | 200 | 8ms | stages, drop_offs, overall_conversion |
| /api/portal/domain-health | 200 | 15ms | count, domains |
| /api/portal/grafana-embeds | 200 | 1ms | base_url_set=true, panels |
| /api/data-freshness | 200 | 2ms | sources, stale_count, warn_count |
| /api/architect/state | 200 | 36ms | `{"snapshots":0,"decisions":0,"track_record":{}}` — **orphan: not read by any page** |
| /api/architect/decisions | 200 | 11ms | `[]` — **orphan** |
| /api/architect/graph | 200 | 11ms | `{"correlations":[]}` — **orphan** |
| /api/portfolio-greeks, /api/options/status, /api/ingestion/status | 200 | <40ms | all fine |
| /api/processes, /api/supervisor, /api/tournament | 200 | <60ms | all fine |
| /api/equities/performance | 200 | 135ms | metrics rank_ic=0.139 ok |
| /api/crypto/performance | 200 | 52ms | accuracy=0.845, auc=0.934 |
| /api/risk-report | 200 | 61ms | full VaR/ES populated |

Root cause for the 404: `_hover_ticker()` (portal_routes.py:2725) reads `data/equities/ticker_snapshots.json` — file is **missing on gmk**. With no snapshot AND no `sec_alert` audit rows for the ticker, it returns None → 404. No nightly job populates that file.

## Page-JS issues

| Page | Issue | File:line |
|---|---|---|
| architect.html | Page calls `/api/portal/lessons` exclusively. Three `/api/architect/*` endpoints exist server-side but no page reads them — they all return empty stubs (`snapshots:0, decisions:0`). Either delete the endpoints or wire them. | architect.html:61-196 vs portal_routes.py |
| models.html | 4 of 6 production models (`mlb_v1`, `nfl_v3`, `nhl_v1`, `weather_v2`) return `null` for `accuracy`/`auc`/`brier`/`rank_ic`. Page renders all metric columns as "—" → entire production row looks unhealthy. The `_metrics_loader` for those domains never populated registry. | models.html:156-202; registry has fields, training pipeline doesn't write them for non-equities/non-crypto |
| festina.html | `composite_trend` and `source_stats` both empty (`n=0`) — page handles empty correctly with explanatory copy ("first run only 9d ago"). Not a bug, just confirming. | festina.html:221-251 |
| markets.html | OK. Renders `/api/data-freshness` + `/api/ipc` + `/api/ingestion/status` + `/api/options/status`. All 4 endpoints return shapes the page expects. | — |
| chatops.html | OK. All 6 chatops endpoints return shapes the page expects. Empty intake/digests render correctly with "no data". | — |
| audit.html, alpha-health.html, settings.html | OK. | — |

## Grafana sibyl-infra missing panels

`deploy/observability/grafana/dashboards/sibyl-infra.json` defines panels with id 1, 2, 3, 4, 6, 8 — **5 and 7 do not exist** in the JSON, but `portal_routes.py:1229,1231` references them in `/api/portal/grafana-embeds`. So Grafana renders "Panel with id 5 not found" iframes for both.

- **Panel 5 (LLM tool-call rate)**: metric DOES exist on gmk Prometheus (`sibyl_llm_response_seconds_count`, `sibyl_llm_budget_used_usd`). **Add panel** with `expr: rate(sibyl_llm_response_seconds_count[5m])`. The hardcoded `event_type="llm_tool_call"` in `sibyl_audit_trail_event_total` only emits `autopilot_canary` and `autopilot_retrain` event_types on this box — that filter would always be 0.
- **Panel 7 (Tailscale state)**: no `tailscale_*` or `node_tailscale_*` series on gmk Prometheus. **REMOVE from embed config** (delete `(7, "infra-tailscale", ...)` entry at portal_routes.py:1231) until a tailscale exporter is deployed.

## Top 5 fixes by leverage

1. **Remove `panel_id=7` Tailscale entry** from `portal_routes.py:1231` — no exporter exists, no path to add one quickly. One-line delete kills a perpetually broken iframe.
2. **Add Grafana panel id 5** to `sibyl-infra.json` with expr `rate(sibyl_llm_response_seconds_count[5m])` (legend per provider/model). Metric already flowing.
3. **Either wire or delete `/api/architect/{state,decisions,graph}`**. They serve `{snapshots:0,decisions:0}` perpetually — dead code surface that future agents will assume is connected. The `architect.html` page repurposed itself to read `/api/portal/lessons` instead, so the original endpoints are orphans.
4. **Populate model metrics for mlb/nfl/nhl/weather in registry**. Models page is functional but visually broken (4/6 production rows show all "—"). Either backfill `accuracy`/`brier`/`hit_rate` from latest training artifacts, or have models.html show domain-specific fallback (e.g., classification calibration for sports).
5. **Backfill or generate `data/equities/ticker_snapshots.json`** so hover-card returns 200 for at least the S&P 500 universe. Currently every ticker hover in the UI 404s. Cheapest fix: add a daily systemd timer that walks the equities universe and writes `{ticker: {last_close, day_change_pct}}` from the existing FMP/Polygon cache. Alternative: change `_hover_ticker` to return a 200 with `{ticker, last_close: null}` instead of None so the UI shows "no price data" rather than failing the fetch.
