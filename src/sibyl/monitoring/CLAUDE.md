# Monitoring / ops-dashboard — operative knobs

Loads when working under `src/sibyl/monitoring/`. Full 2026-05-24 audit-closeout
narrative (6 changes + new endpoints/pages + WAD footers) is in
`docs/SESSION_LOG.md`. Still-operative knobs:

- **`STALE_GRACE_FACTOR = 1.5`** (`ops_dashboard.py`) keeps daily-cadence
  sources `warn` (amber) in the 24h-36h band instead of `stale` (red) at the
  cadence boundary.
- **`TradeApprovalGate` modes** (`off`/`observe`/`live`) in
  `LiveTrader._trade_approval_check`; `sibyl-paper-crypto.service` is pinned to
  `observe` (ADR-005 PROMOTE asymmetry: paper→shadow autonomous, shadow→live
  gated).
- **Endpoints** (all `portal_routes.py`):
  `/api/portal/{futures,dx-live,festina/ocaml-outputs,rolling-ic,calendar/24h,lessons/embeddings_status,deep-hedger}`.
  Page `/portal/futures` (nav `g u`).
- **Boot-composite endpoints** (mirror `/api/portal/tomorrow`; #1062):
  `/api/portal/{live,festina,chatops/overview}` fan each page's per-page boot
  XHR (was 13-14 cold fetches) into ONE in-process response with per-section
  `try/except → {error}` soft-fail. Client `bootComposite()` + per-section
  fallback to the individual `loadXxx()` loaders (KEPT for the 30s poll + WS).
  7 `live` routes factored to behavior-preserving module-level `_read_*`
  helpers (original route → one-line caller).
  **A new portal route MUST be added to `docs/api/portal_openapi.yaml`** or the
  lint OpenAPI-drift + `check_panes_against_routes.py` gates go red.
- **`architect`→`synthesis` page rename** (#1062 slug + #1068 file): the page
  slug, nav (`g x`), and file are all `synthesis` (`pages/synthesis.html`); the
  dead `/api/architect/*` backend remains unused. Renaming a page slug means
  updating file-stem tooling too (the hourly `dashboard_visual_audit.py` globs
  page file stems).

## See also

- `src/sibyl/monitoring/README.md` — component table and architecture
- Root `CLAUDE.md` → "Local Development Services" for restarting the dashboard
