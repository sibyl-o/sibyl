# Sibyl Ops Portal — Performance, Data-Viz & HCI Audit (2026-06-20)

Scope: performance/responsiveness, data-visualization, and HCI/UX of the Ops Portal
(`sibyl.oldham.io`, FastAPI `ops_dashboard.py` + `portal_routes.py` on gmk:8271 behind a
Cloudflare Tunnel + Access). **Out of scope** (covered elsewhere): correctness/wiring bugs
(`docs/audits/dashboard_audit_2026-06-09.md`); the Grafana-vs-custom-portal question
(`docs/research/ops_dashboard_redesign_research.md`).

All findings below survived adversarial verification at `file:line`. Refuted sub-claims were
dropped; `partial` verdicts carry the corrected recommendation (marked **[corrected]**);
severity adjustments from the verifiers are applied.

---

## TL;DR

- **Biggest single sluggishness fix: turn on origin compression.** There is **no
  `GZipMiddleware` anywhere** (`ops_dashboard.py` middleware stack is Bearer→HandlerError→
  SecurityHeaders→CSRF only). First-load static bundle measured **203,121 B raw → 54,295 B gzip
  (73% / ~149 KB saved)**; page fragments **423,584 B → 102,494 B**; `sports.html` 56 KB → 13 KB.
  All of it crosses the residential GMK uplink raw on every cache-bypass fetch. One middleware
  line (`app.add_middleware(GZipMiddleware, minimum_size=500)`, registered **outermost**) is the
  highest-leverage change in this report.
- **Second-biggest: fingerprint static assets + collapse the CSS `@import` chain.** `Cache-Control:
  no-cache, must-revalidate` is forced on `/static/*`, `/`, `/pages/*` → the CF edge **BYPASS**es
  every asset and re-pulls ~220 KB from origin on every cold load; `portal.css` then serially
  discovers **13 `@import` component sheets**. Content-hashed immutable URLs (keeping `no-cache`
  only on the `/` shell) preserve the documented deploy-freshness guarantee while letting the edge
  cache for a year.
- **Event-loop blocking is the worst server-side problem.** 77/77 `api_*` handlers are `async def`
  but the DB is **synchronous psycopg2**; only 1 handler offloads to a threadpool. The 5s topbar
  poll fires `nav` (3 sync DB queries) + `worklist` (~3 sync DB queries) **directly on the single
  event loop**, stalling every other request including `/ws/live`. Convert the hot handlers to
  `def` (their bodies have zero `await`) and/or `asyncio.to_thread`.
- **Poll → WebSocket-push migration (operator-requested, first-class theme).** `/ws/live` +
  `LiveEventBus` already exist and fan out fills/chatops/dispatch. The **5s topbar nav+worklist
  poll (24 req/min/tab)** and the **Live page 30s health/recs polls** should become server push;
  **NAV needs a single server-side 5–10s recompute-and-publish tick** (live marks drift
  continuously — a pure on-event model would freeze it), and **cross-process movers (reconcile,
  trader, rec-gen) must ride PgEventBus**, not the in-process bus. **CI and the command palette
  stay pull** (rare/expensive/operator-triggered).
- **Other cheap origin wins:** flip to `ORJSONResponse` (orjson already a core dep; zero new
  dep); add `visibilitychange` gating (no poll currently pauses in a backgrounded tab —
  ~1,800 req/hr/tab keep firing); de-poll the command palette (4 fetches/60s **even when
  closed** = ~5,760 req/day of pure waste); fix the Live-page timer + listener leak.
- **Data-viz: the portal is a number-wall.** Across 21 fragments there is **one** real
  multi-series chart; the shared sparkline is wired on **2 of 16** StatCard pages; the only
  shared chart widget (`graph.js`) has **zero** consumers. Build **one inline-SVG line/area
  widget** (no CDN — CSP `script-src 'self'` would block one anyway) and light up the topbar NAV
  sparkline, Festina rolling-IC-vs-0.08-trigger line, risk underwater chart, and Festina
  conviction histogram — all backed by data the endpoints already return.
- **HCI: nothing to land the eye on.** The topbar omits the **#1 safety read (kill-switch/halt
  state)**; `--muted #707080` fails WCAG AA (3.5–4.1:1) on the highest-frequency labels; status
  classes `.badge/.bad/.good` have **no CSS at all** (STALE/ERROR render as plain text); there is
  **no font-size scale** (≈230 hardcoded px, no global knob); and `width=1280` makes the
  **documented phone use-case** render at ~30% scale.
- **Quick wins this week (all S):** GZip middleware · ORJSONResponse · `visibilitychange` gate ·
  de-poll command palette · `.badge/.bad/.good` CSS · lift `--muted` · topbar halt cell · scoped
  `.stat-strip .stat-value` sizing.

---

## 0. Measured baseline — live profiling (2026-06-20, Chrome DevTools → CF tunnel)

Captured against the **running** site to ground the findings in real numbers (this is the "before").
The shell is auth-exempt, so this is a real authenticated `#live` load.

| Metric | Measured | Target | Reads as |
|---|---|---|---|
| **LCP** | **3.6 s** | < 2.5 s | Poor |
| TTFB | 922 ms | < 800 ms | Origin/tunnel-bound |
| Render delay | 2.7 s | — | ~22-fetch fan-out building DOM piecemeal |
| **CLS** | **0.43** | < 0.1 | **Bad** — layout reflows for ~3 s as fetches land |
| Origin time (`/pages/live`) | `server-timing: cfOrigin;dur=543` (edge `dur=5`) | — | Origin slow per request (corroborates ENDPOINT-01) |
| Static assets | ~30 × `304`, `cf-cache-status: BYPASS` | — | Revalidation-RTT tax (ORIGIN-02) |
| Compression (browser leg) | `content-encoding: br` ✓ | — | Edge already Brotli → **ORIGIN-01 is the origin→edge leg only** |

Live load confirmed concrete fetch redundancy on Live: `/api/trading` ×2, `/api/portal/portfolio/nav`
twice (`curve=false` + `window_h=168`), `recommendations?status=pending` ×2 — the CLIENT-01 fan-out
*plus* duplicates. Chrome's own `DocumentLatency` insight independently estimates **~820 ms LCP
recoverable** from faster server response (corroborates ORIGIN-01 + ENDPOINT-01). Console: clean.

**CLS 0.43 is a measured finding static analysis could not surface:** the ~22 async fetches inject
content into unsized containers, so the page visibly jumps for ~3 s — felt as jank and a direct
contributor to the "hard to gather what's going on" complaint. The fix rides with the fan-out
reduction (CLIENT-01) + **reserving layout** (skeleton placeholders sized to final content via the
dead `empty_states.css`, EMPTY-04).

**Mobile:** at a 390 px viewport the `width=1280` meta renders at ~30 % scale (A11Y-VIEWPORT-01) —
screenshot-confirmed: the 240 px sidebar eats ⅓ of the width, the "What's trading" table is clipped
mid-column, and the topbar wraps ("Day P&L" → two lines, clock clipped).

---

## 1. Performance & responsiveness

Ordered by leverage. The delivery path is sound at the CF **edge** (HTTP/2, TTFB ~95–135 ms,
edge brotli on the browser leg) — every win below is on the **origin→edge leg** (the residential
uplink) and the **client**.

### 1a. Origin efficiency (highest leverage)

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| ORIGIN-01/DELIV-01 | P1 | **No response compression.** Stack is Bearer/HandlerError/SecurityHeaders/CSRF (`ops_dashboard.py:2437/2446/2497/2578`); `gzip` is imported only to *read* log files (`portal_routes.py:691,765`). Measured **203,121→54,295 B (73%)** static; fragments **423,584→102,494 B**. cloudflared does **not** compress origin→edge, so raw bytes hit the home uplink. | Add `GZipMiddleware(minimum_size=500)` **after the last `add_middleware` (after :2578 → outermost)** so it wraps responses after CSRF/security headers. Verified safe on installed Starlette 1.2.1: skips WS scopes, honors `Accept-Encoding`, won't double-compress, excludes SSE, adds `Vary`. **Do not touch `Cache-Control`.** **[corrected: outermost, not "near 2437"]** | S |
| ORIGIN-02/DELIV-04 | P1 | **Forced `no-cache` + no fingerprinting** on `/static/*`,`/`,`/pages/*` (`ops_dashboard.py:2492-2494`) → CF `cf-cache-status: BYPASS`, ~220 KB re-pulled from origin every cold load; ~32 revalidation RTTs through the tunnel. | Content-hash asset URLs (`portal.<hash>.js`) with `Cache-Control: public, max-age=31536000, immutable`; keep `no-cache` **only on `/`**. No build step needed: `_read_index_html()` (`portal_routes.py:417`) **already rewrites HTML** via `_stamp_csp_nonce()` — add the asset-URL rewrite as a second pass there. Prefer path-hashing over `?v=` (CF/intermediaries may strip query strings). | M |
| ORIGIN-05 | P1 | **CSS `@import` waterfall.** `portal.css:12-34` pulls 13 component sheets; browser must parse `portal.css` before discovering them. **[corrected:** over HTTP/2 these multiplex, so it's *one extra parse-then-discover RTT layer + 13 uncompressed bodies*, **not** 13 serial RTTs.**]** | Concatenate the 13 into `portal.css` at deploy (trivial `cat`, preserve source order) **or** emit explicit parallel `<link>` tags in `index.html`. Pairs with the hashing above (one immutable concatenated `portal.css`). | S |
| ORIGIN-03 | P2 | **Stdlib `JSONResponse`** despite `orjson>=3.11.9` core dep. App sets no `default_response_class` (`ops_dashboard.py:2340`); heavy dicts (positions ledger, sports snapshot) serialize via `json.dumps` (slower, `ensure_ascii`, no compact separators). | `default_response_class=ORJSONResponse` in `FastAPI()`. FastAPI's ORJSONResponse already sets `OPT_NON_STR_KEYS\|OPT_SERIALIZE_NUMPY` (neutralizes the str-key/numpy risks). **NaN delta is a fix, not a regression** (stdlib emits invalid `NaN`; orjson emits `null`) — smoke-test risk/calibration endpoints that can emit non-finite floats. | S |
| DELIV-02 | P2 | **Identical 93 B CSRF cookie on every response** (`ops_dashboard.py:2568-2575`); `_CSRF_TOKEN` is a per-process constant. Re-sent on `/static`, `/pages`, `/health`, 401s. **[corrected:** does **not** "restore cacheability" — those paths already carry `no-cache`; the only win is header bytes on the origin→tunnel leg (client leg is HPACK-compressed).**]** | In `_CsrfMiddleware.dispatch`: skip `set_cookie` for `_CSRF_EXEMPT_PREFIXES` (incl. `/static/`), and otherwise only set when `request.cookies.get(name) != _CSRF_TOKEN`. The `/` shell + 5s nav poll guarantee bootstrap + rotation refresh. Add a regression test. | S |
| DELIV-05 | P3 | HTTP/3 advertised (`alt-svc h3`) but verify it's enabled (helps the runbook's cellular/hotel use-case). Edge toggle, no code. | Confirm HTTP/3 ON in CF dashboard; pair with ORIGIN-02 so h3 serves from edge cache. | S |

### 1b. Client load

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| CLIENT-01 | P1 | **Idle Live page ≈44 req/min/tab** (**[corrected** up from 36: `_healthTimer` fires `bootSystemHealth`+`bootStats` = 6 fetches/30s, not 4**]**) ≈ 63k req/day/tab, uncompressed, 3 auth layers each. | De-poll command palette (next row); convert topbar+health+recs to WS push (1b/1c); `visibilitychange`-gate the rest. | M |
| CLIENT-01b/ORIGIN-05(ep) | P2 | **No `visibilitychange` gating** — backgrounded tabs keep polling (`portal.js:55/476`, `command_palette.js:213`). Verified arithmetic: **720 nav + 720 worklist + 120 CI + 240 palette = 1,800 fetches/hr/tab.** `lastTopbarFetch` (`portal.js:43`) is declared-but-dead. | `if (document.visibilityState !== 'visible') return;` at the top of each poll callback + an immediate refresh on `visibilitychange→visible` (pattern already in `latency_audit.js:152`). | S |
| CLIENT-07/CLIENT-05 | P2 | **Command palette polls 4 endpoints every 60s even when closed** (`command_palette.js:213` → `/api/strategies`,`/api/models`,`/api/trades`,`/api/audit-trail`) ≈ 5,760 req/day waste. **[corrected:** `command_palette.js` is the **live** palette (capture-phase override at :279-287); the `portal.js` open-only refresh is the **shadowed/dead** path.**]** Also **Fuse.js 23.8 KB (14.5% of JS) loaded first/blocking** for a `⌘K`-only feature with a working substring fallback. | Drop the 60s `setInterval`; refresh the index on `open()` only (or 5-min cache). **Lazy-load Fuse on first palette open** (inject `<script>`; existing substring fallback covers the gap, then `rebuildFuse()` upgrades). | S |
| CLIENT-03 | P2 | **Live-page timer + listener leak.** `navigate()` (`portal.js:103-159`) has **no teardown**; `live.html:131` `bootStats` is the one unguarded callback → **4 fetches/30s leak** after leaving Live (`/api/trading`,`/api/risk`,`recommendations?status=pending`,`portfolio/nav`). **[corrected** down from 6 endpoints/12 req/min; capped at 2 timers, cheap reads.**]** Worse: `App.on` (`portal.js:480`) has **no `off`** → the `kill_switch_change` listener leaks one handler **per visit** (unbounded; each fires 4 more fetches). | Add a `App.pages[old]?.teardown?.()` hook in `navigate()` (try/catch); `live.teardown` clears both timers **and** removes the listener (requires adding `App.off`). Interim: give `bootStats` the same mount-check-and-`clearInterval` guard the other pages use. | S |
| CLIENT-05b | P2 | **165 KB JS eager on first paint;** `workspaces.js`/`portal_popout.js`/`latency_audit.js` (~32 KB) are render-blocking with no `defer`. | Add `defer` to those three (safe: `portal.js` stays eager and assigns `window.SibylPortal` before any deferred script runs). Trims parser-blocking + parse time (they still run before `App.init`); the headline byte win is the Fuse lazy-load above. | S |
| CLIENT-04 | P2 | Page fragments re-fetched uncompressed every nav with **no ETag** (`/pages/{name}` returns bare `HTMLResponse`, never even 304s). **[corrected:** the CSP nonce is a **per-process constant** (`ops_dashboard.py:45`), so fragment bodies are **already byte-stable** within a process — an ETag 304s correctly **without** decoupling the nonce.**]** | GZip (ORIGIN-01) is the byte win (~73–77%). Separately, emit `ETag = f'"{CSP_NONCE}-{int(mtime)}"'` + `If-None-Match` on `/pages/{name}` for cheap in-session 304s. **Drop** the nonce-decoupling idea (solves a non-problem, adds CSP risk). | M |

### 1c. Poll → WebSocket push (operator priority — detailed)

The substrate exists and is single-worker (`sibyl-dashboard.service` runs uvicorn with **no
`--workers`**, so an in-process publish reaches every WS client): `LiveEventBus`
(`portal_routes.py:212`, `publish`/`publish_sync`, bounded per-sub queue), `/ws/live`
(`portal_routes.py:7655`, auth/origin/reconnect-backfill), and a client dispatcher keyed on
**`evt.event`** (`portal.js:486-491`) with an `App.on()` registrar. Today **no listener updates
the topbar** — it is pure 5s poll.

**Two load-bearing corrections the verifiers established (both producers run in *other*
processes):**
1. The envelope field is **`event`**, not `type` (`ops_dashboard.py:1964` emits
   `{"event":"settlement",...}`; a `type` key would never dispatch).
2. `kill_switch_change` is published **only** by the dashboard's own operator POSTs
   (`portal_routes.py:2898/2941`). Engine-tripped halts (VPIN/drawdown/reconciliation), NAV
   marks (reconcile process), new recs, anomaly lessons, matured cohorts all run in **separate
   systemd units** → they must reach the dashboard bus via the **PgEventBus LISTEN/NOTIFY
   bridge** (the exact mechanism `SettlementToLiveBridge`/`ChatActionsListener`/
   `DispatchTasksListener` already use), not in-producer `publish_sync`.

| Poll today | Becomes | Server emits / from where |
|---|---|---|
| **Topbar NAV** (5s, `portal.js:509`) — `nav` recomputes 3 sync DB queries/call; live marks drift continuously | **Push, server-timer-driven** | A single dashboard-side **5–10s timer** recomputes the cheap snapshot and `publish`es `{event:'nav', total_nav_cents, day_pnl_cents}` **only on change** → one compute fanned to all tabs (not N pulls). Cross-process fills/marks ride **PgEventBus** from the reconcile unit. A pure on-event model would **freeze NAV between fills** — avoid. |
| **Topbar worklist** (5s, `portal.js:510`) — aggregates 5 surfaces, ~3 sync DB queries, uncached | **Push on mutation** | `{event:'worklist_changed'}` (or delta) from the 5 discrete producers (kill-switch flip, rec enqueue, anomaly lesson, service-failure, festina cohort) via **PgEventBus**; client refetches `/api/portal/worklist`. |
| **Live health/recs** (30s, `live.html:122/126`) — comment admits "the recommendation_* WS events the page used to subscribe to are never published, so poll" | **Push** | Re-enable `recommendation_pending`/`recommendation_decided` (the `recap_bar` already listens); halts via the same bridge. |
| **CI health** (30s, `portal.js:476`) | **Stays pull, de-fanned** | Already a shared `_CICD_CACHE` (`portal_routes.py:907`). Optionally publish once when the cache refreshes, but `gh`-CLI-backed + rare + operator-glanceable → keep the poll. |
| **Command palette** (60s ×4) | **Stays pull, on-open** | Operator-triggered; build the index on `open()`. |

Client: register `App.on('nav', …)` + `App.on('worklist_changed', …)` to patch
`#topbar-nav`/worklist; **keep a 60s reconciling poll** (the bus drops on slow-consumer overflow,
`portal_routes.py:260`) gated on `visibilityState==='visible'`. Effort **M–L** (the PG bridge
wiring is the real cost; the payoff is eliminating the dominant 5s poll).

### 1d. Expensive endpoints (event-loop blocking)

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| ENDPOINT-01 | P1 | **Sync psycopg2 inside `async def`.** DB is `ThreadedConnectionPool` (`db.py:170`); **77/77 `api_*` handlers are `async`, only 1 offloads** (`portal_routes.py:2782`). `nav` (`:3146`) and `worklist` (`:6915`) bodies have **zero `await`** yet run 3+ blocking queries each on the single loop → one slow/locked query freezes the whole dashboard incl. `/ws/live`. | Convert the two hot endpoints to **plain `def`** (Starlette runs them in its threadpool; `require_role` Depends still resolves). For handlers that *do* await, wrap the blocking body in `asyncio.to_thread`. **Mitigate the AnyIO-40-threads vs DB-pool-16 mismatch** (raise `DB_MAX_CONNECTIONS` or lower the AnyIO limiter) and pair with caching below. Audit each handler for `await` before flipping. | M |
| ENDPOINT-02 | P1 | `nav` uncached, ~3 DB queries/call; underlying `broker_balances`/`positions_ledger` only move every ~10 min (reconcile cron). **[corrected:** 720 *calls*/hr ≈ **2,160 queries**/hr/tab.**]** | Module-level `_NAV_CACHE` (`_TTLCache`, 5–15 s, **keyed on `(curve, window_h)`** so topbar `curve=false` and Live `curve=true` don't collide), mirroring `_CICD_CACHE`. Superseded by the WS push above. | S |
| ENDPOINT-03 | P1 | `worklist` uncached; aggregates risk-state + rec-file parse + LessonsStore + 2 festina DB queries + ResearchQueue per call. The **90-day festina-cohort maturity check runs 720×/hr** to answer a question that changes ~quarterly. | `_WORKLIST_CACHE` (30 s) + decouple the cohort check into its own ~1 h cache (or compute in the reconcile cron). | S |
| ENDPOINT-06 | P3 | `RecommendationQueue.pending()` re-reads + re-parses the recs file per worklist call (`recommendations.py:186-191`), sync file IO inside async. | Route through the `_cached_read` mtime+TTL pattern, or let the worklist cache absorb it. | S |

---

## 2. Data-visualization opportunities

The portal renders inherently time-series quantities (NAV, PnL, IC/IR, drawdown, exposure,
conviction, tails) as **latest-value scalars in number-walls or table cells**. Across 21
fragments there is **one** real multi-series chart (`alpha-health` rolling IC); the shared
StatCard sparkline is fed on **2 of 16** pages; the only "chart" widget, `graph.js`
(`DependencyGraph`), has **zero** consumers. Four pages each hand-roll their own inline-SVG
sparkline with no shared scaling code.

**Build this first — it unblocks the rest:**

| id | sev | opportunity | endpoint / page / type | effort |
|---|---|---|---|---|
| WIDGET-LINE | P1 | **No reusable line/area chart primitive.** Add `js/widgets/line-chart.js` (dependency-free inline SVG via `createElementNS`; supports multi-series + optional threshold line + area mode + per-panel y-axes). **CSP `script-src 'self'` (`ops_dashboard.py:2451`) blocks a Chart.js/uPlot CDN outright** — in-house is the only viable path. Model the API on the `alpha-health` code; promote `stat-card.js`'s private `renderSpark` into an exported `SibylWidgets.Spark`. | new widget → consumed by the four rows below + de-dupes `alpha-health`/`risk`/`paper-trading` hand-rolls | M |

**Highest at-a-glance comprehension wins (all on data already returned):**

| id | sev | opportunity | endpoint → page → chart | effort |
|---|---|---|---|---|
| TOPBAR-NAV | P1 | **Topbar NAV is bare text and discards the curve** (`portal.js:509` `curve=false`). The most-looked-at element shows two scalars; operator can't see trend without leaving for Live. **[corrected:** `renderSpark` is **private** (export it at `stat-card.js:84`); the curve is **dicts not ints** (`.map(p=>p.nav_cents)`); and **do not ship ~430 six-field dicts on the 5s poll** — `history()` doesn't downsample, that's ~65–78 KB raw. **]** | `/api/portal/portfolio/nav` → topbar → 70px inline sparkline. Add a lean `fields=nav`/decimated shape **or fetch the curve on a separate 60s interval** (the two scalars need 5s, the trend doesn't). Keep wire cost <5 KB. | S |
| FESTINA-IC | P1 | **Festina rolling-IC vs the ADR-002 0.08 trigger is an 8-row table** (`festina.html:508-538`) — a slow approach to the kill criterion is invisible. The identical series is already a labeled line w/ threshold on `alpha-health`. **[corrected:** there is **no "LineChart widget"**; port the `alpha-health.html:248-330` inline-SVG threshold chart (extract to a shared helper). `festina/details` doesn't ship the trigger — hardcode `0.08` with the `alpha-health` fallback.**]** | `festina/details` `composite_trend` → festina → threshold line (red below 0.08); table collapsed below | S |
| UNDERWATER | P2 | **Drawdown is a sorted scalar bar-list** (`risk.html:283-307` `bootDrawdownTable`); depth+duration lost. The full `{ts,equity_cents}` series (≤200 pts) is **already in the same `/api/portal/risk/series` payload** (`portal_routes.py:1202`). **[corrected:** function is `bootDrawdownTable` not `renderDrawdown`; drawdown is Top-20 **#10** not #6; **hand-roll** like the existing equity sparkline — no widget exists.**]** | `risk/series` → risk → underwater area (running peak; `(eq−peak)/peak`, red fill, baseline at 0) | S |
| CONVICTION-DIST | P2 | **Festina conviction distribution is invisible** — only top-10 HOLD/EXIT tails shown (`portal_routes.py:6578-6599`). A histogram w/ the gate line answers "are we one name away from a trade?" — directly addresses the dormant-book incident class. **[corrected:** `min_conviction` is **not** currently shipped (read it via `_read_festina_weights_cached`); hand-roll bars like the verdict stacked bar; **not** `W.Graph`.**]** | new aggregation on `festina/details` (`width_bucket(composite,lo,hi,20)` on the known `run_id`) → festina → histogram + gate marker | M |
| SPARK-WIRE | P2 | **Shared StatCard sparkline fed on only 2/16 pages.** **[corrected:** of the named tiles, only **realized-PnL is free** (add `realized_pnl_cents` to the `nav.py:310` SELECT — column already persisted); day-PnL/positions-drift/risk-VaR/models-IC each need a **server-side series first** — do not advertise as free.**]** | `nav.py` realized column → live.html (free); the rest need backing series | S then M |
| PNL-STACKED | P2 | **Per-sleeve PnL, gross-vs-net shadow-pnl, and a calibration reliability plot are all missing on data already returned.** `pnl/by-sleeve` (`:5547`) is **wholly unconsumed**; `festina/shadow-pnl` returns `net_series`+`cost_drag_pct` (`:5950`) but the UI shows gross-only. **[corrected:** calibration lives on **`/api/portal/validator_progress`** (`:3450`, raw `(p,y)` pairs, multi-domain) — **not** crypto-flywheel (crypto-scoped, no pairs); render honest `not_tracked` empties; roll exposure $ from `total_basis_cents`, not by-domain counts.**]** | by-sleeve→positions (stacked bar); shadow-pnl→festina (2-line gross/net); validator_progress→new ~10-bin reliability diagram | M |
| STATSOUP | P2 | **Number-wall pages** (festina 7 / audit 6 / strategies 6 tiles) have **no resting-state hierarchy**. **[corrected:** conditional `valueClass` coloring **already fires on alert** (kill-switch turns red) — the real gap is no **stable, larger anchor** before an alert and no size emphasis; `conditional_formatting.css`/`density.css` primitives already exist.**]** | add `.stat-card--primary` size/position tier; demote pure counts; sparkline the series-shaped tiles | S |

**Consolidation targets (inventory):** `alpha-health.html:285-317` (multi-series + threshold),
`risk.html:231-269` (small-multiples + per-panel y), `paper-trading.html:140-155` (cell
sparkline), `cicd.html:568` (unicode-block densogram — **leave as-is**, deliberately text-only).
Delete or repurpose dead `graph.js` (`DATAVIZ-GRAPHJS-01`, P3).

---

## 3. HCI / UX audit

### 3a. Typography & legibility (the "small text, hard to read" complaint)

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| TYPO-CONTRAST-01 | P1 | **`--muted #707080` fails WCAG AA** (4.06:1 on `--bg`, 3.77 on `--panel`, 3.55 on `--panel-hi`) and carries the highest-frequency small labels: `.stat-label`/`thead th`/`.nav-key`/`.gate-name`/`.tape-label` at 10–10.5px. **42 references site-wide**, single definition `portal.css:43`. | Lift to **`#9a9aa8`** (verified **6.61:1** on `--panel` — *more* headroom than the original "~6.0" estimate) or `#8a8a98` (5.39:1, bigger gap from `--text`). One-line change; semantic green/red/amber untouched so hierarchy holds. Leave the decorative `rgba(112,112,128,.15)` tint at `:502`. | S |
| TYPO-SCALE-02 | P1 | **No font-size scale.** ~230 hardcoded px literals (zero `rem`, no `--font-size-*` token); **~52 sub-11px declarations** (down to 8.5px); no global "make everything a notch bigger" knob. | Add `--font-scale:1` + a rem ladder (`--fs-xs/sm/base`) to `:root`; **modify the existing `html,body` rule** (`portal.css:65-74`) to `html{font-size:calc(16px*var(--font-scale))}`; migrate top selectors (`density.css .h-*`, `.gate-name`, `.stat-label`). **[corrected:** the risk selectors `.trade-tape 28px`/`1280px grid` named in the draft **don't exist**; the real exposure is **18 fixed-px row heights** + fixed grid tracks (cap `--font-scale` ≤~1.15).**]** Toggle on existing `settings.html` (localStorage). | M |
| TYPO-INVISIBLE-04 | P2 | `recap-label #555562` (2.5:1), sports `--sp-text-dim @0.40` (3.15:1), `.stale {opacity:0.40}` (**1.61:1, unreadable**) — at the smallest sizes in the app. **[corrected:** these are **below** the AA-normal 4.5:1 bar (they're <14px, so the 3:1 large-text exemption doesn't apply) — understated, not over.**]** | recap→`#8b8b98` (~5.5:1); `--sp-text-dim` α `0.40→0.58`. **`.stale` cannot be fixed by opacity** (`--muted` caps at 3.77:1 even at full α) — signal staleness on **background/border**, keep text at full `--muted`; reserve `0.40`+line-through for `.stale-1d`. | S |
| TYPO-SUB11-05 | P2 | **17 sub-10px declarations** (8.5px `.sp-finished-label`/`.sp-edge-key` with uppercase + 0.22em tracking — the least-legible content). **[corrected:** they inherit body `line-height:1.4`, **not** 1.0; `--fs-xs` doesn't exist yet (forward dep on TYPO-SCALE).**]** | 11px floor for info-bearing text; drop `text-transform:uppercase` + tracking ≤0.08em on the worst offenders; retest `sports` `min-width:44px` cells for overflow. | M |
| TYPO-DEADTOGGLE-03 | P2 | **Density mode is dead CSS.** `density.css` `.tight`/`.table--gridlines`/`.stat-strip.tight` are defined but applied **nowhere**; default tables already run `line-height:1` (operator stuck at max density). | **Invert semantics:** author a comfortable default, opt into `[data-density=compact]`; persist `localStorage 'sibyl-density'` (mirrors `sibyl-api-key`), apply on boot before paint. Note: requires *new* looser rules — today's `.tight` only goes 1px tighter. No sticky-header break (`thead`+`td` shrink in lockstep). | M |
| TYPO-VIEWPORT-06 | P3 | `width=1280` pins the layout; large monitors letterbox/scale instead of reflowing. *(Merged with A11Y-VIEWPORT-01 below — same root.)* | see A11Y-VIEWPORT-01 | M |

### 3b. Information hierarchy

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| GLANCE-01 | P1 | **Topbar omits kill-switch/halt state** — the #1 safety read. The generic "Alert" cell shows `worklist items[0]` only, and a halt can be **outranked** by a newer high-sev anomaly/service-failure (`portal_routes.py:6964/7061/7136`, severity-desc sort). Live-page halt tile is amber/muted, never red. **[corrected:** the draft's "drive it from the WS event" is **unsafe** — `kill_switch_change` fires only for dashboard-initiated halts; **auto-trips never reach the in-process bus**.**]** | Add a dedicated HALT cell (red+solid when >0, icon-only at 0) **driven by POLL** — fold `/api/portal/halts/active` into the existing 5s topbar `Promise.all`; treat `kill_switch_change` as an **invalidation hint** (`App.on(...)→refreshTopbar`). Use `portal.css:162` `sev-high` red. Optional heartbeat dot off `/api/portal/data-freshness`. | M |
| HERO-02 | P1 | **Entry-page hero numbers render at body weight.** `tomorrow.html:12-33` ships raw `<div class="stat-value">`; `.stat-value` is sized **only under `.topbar`** (`portal.css:150`) — the "Operator Decision Surface" hero counters look like form labels. | Scoped rule: `.stat-strip .stat-value{font-size:20px;font-weight:700;font-family:var(--font-mono)} .stat-strip .stat-label{font-size:10px;text-transform:uppercase;color:var(--muted)}`. **Verified collision-free** (topbar `.stat-value` is not inside a `.stat-strip`; every other strip renders `.stat-card`). | S |
| BADGE-03 | P1 | **`.badge`/`.bad`/`.good` have NO CSS** (grep exit 1) yet are used **~49× across 12 pages** for STALE/ERROR/PROMOTE flags → render as plain text. **[corrected:** `.warn`/`.pos`/`.neg`/`.muted` **do** exist as color helpers, so `badge warn`/`neg`/`pos` already get text color — they lack only the chip; only bare `badge`/`.bad`/`.good` are fully unstyled.**]** | Add a chip class scoped to `.badge` compounds (reuse the `.pill` `rgba(...,.15)` pattern), and give **bare `.bad`/`.good` color-only** so toggling `.bad` on a stat number (`tomorrow.html:243`) doesn't paint an unwanted chip background. | S |
| MONEY-05 | P2 | **Live money hero is 5 equal-weight cards;** Day-P&L/NAV/halts get no prominence; halts is amber (collides with routine "stale" amber), never red. | Promote Day-P&L (span-2, sign-colored); halts→solid-red on >0. **[corrected:** `valueClass` lands on the inner `.stat-num`, **not** the card root — toggle `crit` on the `[data-stat=halts]` wrapper (`el.classList.toggle('crit',halted>0)`) and style `[data-stat=halts].crit`; don't edit the shared `.stat-num` 28px globally.**]** | M |
| EMPTY-04 | P2 | **`empty_states.css` (.empty-state/.error-state/.skeleton) is dead** — 20/21 pages hand-roll faint `class="muted"` placeholders (~69 sites); operator can't tell "nothing to do" (good) from "load failed" (bad); loading shows a bare `…` (reads as frozen). | Shared `App.renderEmpty/renderError/renderLoading` helpers routing through the existing components; **set `.error-state .detail` via `textContent`/`escapeHtml`** (`portal.js:822`) for backend-derived strings. Converge incrementally (helper first, then tomorrow/live/recommendations). | M |
| ENTRY-06 | P3 | Default route is `live` (ops-heavy) while the two ★ decision pages aren't the landing surface. | Gate behind a `DEFAULT_PAGE` const; consider `tomorrow` (measure its first-paint vs Live first). | S |

### 3c. Navigation / IA

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| NAV-04 | P1 | **Cmd-K palette hardcodes 9 pages** (`command_palette.js:29`) → **12 of 21 unreachable** via palette (incl. tomorrow/recommendations/festina/futures). The exact bug `portal.js:16-24` already fixed for the router by deriving from the DOM. `GO <page>` verb shares the stale list → silently no-ops. | Derive `PAGES` from `.nav-link[data-page]` (reuse `App.PAGES`); generate both entries and `GO` resolution from it. Preserve bespoke verbs (HALT/APPROVE/ASK). Self-healing. | S |
| NAV-02 | P1 | **Advertised chords `g p t` (Paper) and `g r r` (PRs) are dead** — no multi-key parser; `g p`→paper-soak, `g r`→risk (trailing key dropped), **silently landing on the wrong page**. **[corrected:** the pages **are** reachable via mouse **and** Cmd-K (they're nav-links) — the precise defect is silent mis-navigation, not unreachability.**]** | Reassign to free single-key chords (verified free): `g b`→paper-trading, `g q`→prs; update the `index.html` labels. (Two-line map + two labels.) | S |
| NAV-01 | P2 | **21-page flat sidebar, no grouping** — scannability/onboarding gap. **[corrected:** lowered P1→P2 — power users have Cmd-K + g-chords, so not "memorization-only"; the win is new/infrequent operators + visual scan.**]** | ~4 labeled `<div class="nav-group-label">` sections (DECIDE/TRADE/VALIDATE/OPERATE). **Verified safe:** the drift-check regex matches only `class="nav-link"`, routing is class/attr-scoped, no `nth-child` targets the nav. | M |
| NAV-07 | P2 | **Chord/palette/workspace machinery has zero onboarding;** `?` silently toggles dev-mode (collides with the universal "show shortcuts" convention). | `?` → keyboard-shortcut overlay **generated from the live keymaps** (export `PAGE_KEYS`/`G_PAGE_KEYS` from portal.js, `VERBS` from command_palette.js, workspace hotkeys from workspaces.js — so it can't drift). Move dev-mode to `Ctrl+Shift+D`. Add a verb hint to the Cmd-K empty state. | M |
| NAV-03 | P2 | **Number glyphs 8/9 contradict their keys** — sidebar shows `8·Festina`/`9·Synthesis` but key `8`→Synthesis, `9`→CI/CD (Festina was inserted into the number run without a `PAGE_KEYS` slot). | Option A: drop Festina's numeric glyph (give it a decorative symbol), renumber `9·Synthesis→8`, add `9·CI/CD` — restores glyph↔key parity. Edit `index.html`+`portal.js` together; consider a drift-check assertion. | S |
| NAV-05 | P2 | **Glyph alphabet overloaded:** `★` and `π` each label two pages; 7 one-off symbols. **[corrected:** "six one-off"→**seven**; drop the unreproducible "14 styles" figure.**]** | Re-glyph **PRs** (not Paper — `SESSION_LOG.md:1599` documents `π·Paper`); differentiate the two `★`. Inner-`<span>`-only edits, zero functional risk. | S |
| NAV-06 | P3 | Six pages surface overlapping trading state. **[corrected:** lowered P2→P3 — the "re-fetches same endpoints" claim is **refuted** (only `positions/ledger` is shared; NAV can't diverge — both use the unified endpoint); 4/5 pages **already** have descriptive subtitles.**]** | Add the missing one-line subtitle to `live.html:1`; optionally a one-paragraph IA contract in docs. No code dedup (no perf to recover). | S |

### 3d. Accessibility & responsive

| id | sev | finding | fix | effort |
|---|---|---|---|---|
| A11Y-VIEWPORT-01 | P1 | **`width=1280` breaks the documented phone use-case** (runbook: HALT-from-phone). On a 390px screen the UI scales to ~30% → 12.5px→~3.8px, a risk-gate tile ~3px tall. Only **two `@media` rules exist**, neither a layout breakpoint. | `width=device-width` **shipped together with** shell+grid breakpoints (`@media max-width:768px`: `.app-shell→1fr`, sidebar→drawer/tab-bar, `.grid.cols-*`/`.gates`/`.heartbeats→1fr`, wrap `table.dense` in `overflow-x:auto`). **Device-width alone trades 30%-scale for 2-axis pan** — don't land the meta change solo. New `css/components/responsive.css` inherits `/static` no-cache (add **no** long max-age). Keep 1280 desktop density above the breakpoint. | M |
| A11Y-SORTTH-03 | P2 | **Sortable `<th>` are click-only** (`table.js:53-71`) — no `tabindex`/`role`/`keydown`/`aria-sort`; systemic across 19+ DenseTable pages **plus** `sports.html`'s independent `.sp-table`. Portal otherwise leans on keyboard nav. | `th.tabIndex=0; role=columnheader`; Enter/Space keydown fires sort; set `aria-sort` in the indicator loop (reuses `density.css:61` focus ring). **Only make sortable columns focusable** (bound tab-stops). Apply to `sports.html:834` too. | S |
| A11Y-ICONBTN-02 | P2 | Icon-only `⌘K` (`index.html:35`) and Workspace (`:22`) buttons have **`title=` only, no `aria-label`**; menu state never announced. Portal-wide ARIA is essentially absent (2 `aria-label` total). | Add `aria-label` to both; `aria-haspopup="menu"` + sync `aria-expanded` at **all three** menu-visibility sites in `workspaces.js` (toggle/close/outside-click). | S |
| A11Y-CONTRAST-05 | P3 | *(Duplicate root of TYPO-CONTRAST-01 — same `--muted` fix resolves it.)* | see TYPO-CONTRAST-01 | — |
| A11Y-STATTILE-04 | P3 | Stat/gate/heartbeat tiles are unlabelled div-soup (no `<dl>`/`role=group`). | `role="group"`+`aria-label`(title) on StatCard/`.gate`/`.heartbeat-cell` roots. | S |
| A11Y-REDUCEDMOTION-06 | P3 | `.skeleton` infinite shimmer + `.pulse-update` ignore `prefers-reduced-motion` (only `decay_flash.css` honors it). | Global `@media (prefers-reduced-motion:reduce){.skeleton,.pulse-update{animation:none}}`. | S |
| A11Y-SKIPLINK-07 | P3 | No skip-link; SPA route changes don't move focus → ~20 tab presses past nav each navigation. | Add a visually-hidden skip-link + `main tabindex=-1`; move focus to the page title after each route render. | S |

---

## Quick wins (this-week, S-effort, high-leverage)

- [ ] **GZip middleware** — `app.add_middleware(GZipMiddleware, minimum_size=500)` **outermost**
      (after `:2578`); don't touch `Cache-Control`. *(~73% on static + fragments + JSON.)*
- [ ] **`default_response_class=ORJSONResponse`** at `ops_dashboard.py:2340` *(zero new dep)*.
- [ ] **`visibilitychange` gate** on all poll callbacks + immediate refresh on re-focus
      *(kills ~1,800 req/hr/tab in backgrounded tabs)*.
- [ ] **De-poll the command palette** (drop `command_palette.js:213` 60s interval) +
      **lazy-load Fuse on first open** *(~5,760 req/day + 24 KB off first paint)*.
- [ ] **`.badge/.bad/.good` CSS** (chip scoped to `.badge`, color-only bare) — restyles ~49 flags.
- [ ] **Lift `--muted`** `#707080→#9a9aa8` (one line, clears AA at 6.6:1).
- [ ] **Topbar HALT cell** (poll-driven, red on >0) — the #1 missing safety glance.
- [ ] **Scoped `.stat-strip .stat-value` sizing** — fixes the `tomorrow` hero.
- [ ] **Cmd-K palette: DOM-derive the page list** — makes all 21 pages jumpable.
- [ ] **Reassign dead chords** `g b`/`g q` + fix glyph-8/9 parity.

## Sequenced roadmap

**Wave 1 — perf quick-wins (mostly S, ship first):**
1. GZip middleware → 2. ORJSONResponse → 3. `visibilitychange` gate → 4. de-poll palette +
   lazy Fuse → 5. `_NAV_CACHE`/`_WORKLIST_CACHE` TTL caches (+ decouple festina-cohort cache) →
   6. Live timer/listener teardown. *(1–4 independent; 5 pairs with the `def`-conversion in Wave
   3 but ships safely alone.)*

**Wave 2 — viz + legibility (S–M):**
1. `--muted` lift + `.badge/.bad/.good` CSS + scoped `.stat-strip` sizing + empty/error helpers
   *(all CSS/helper, independent)* → 2. **build `line-chart.js`/exported `Spark`** *(unblocks the
   rest)* → 3. topbar NAV sparkline + Festina IC threshold line + risk underwater + conviction
   histogram → 4. `--font-scale` token + density toggle (settings.html). *(3 depends on 2; the
   font-scale + density toggle are independent.)*

**Wave 3 — IA / structural + poll→WS (M–L):**
1. Asset fingerprinting + CSS `@import` collapse + ETag on `/pages/*` *(depends on the
   `_read_index_html` rewrite pass)* → 2. event-loop fix (`def`-convert hot handlers; raise DB
   pool / lower AnyIO limiter) → 3. **poll→WS push** (PgEventBus bridges for NAV/worklist; client
   `App.on` handlers + 60s backstop) *(depends on 2 + the caches from Wave 1)* → 4. nav grouping +
   shortcut overlay + Cmd-K fix → 5. responsive breakpoints + `width=device-width` + a11y
   (sort-th, ARIA, skip-link, reduced-motion).

## Strategic note

The 2026-04-25 research (`docs/research/ops_dashboard_redesign_research.md`) recommended retiring
this FastAPI page for Grafana; the codebase instead doubled down on the bespoke Bloomberg-density
portal (WebSocket bus, command palette, workspaces, multi-monitor pop-out). This audit takes the
path actually chosen as given and asks only how to make it fast, legible, and glanceable — every
recommendation here (origin compression, fingerprinting, poll→WS push, an in-house SVG chart
widget forced by CSP `script-src 'self'`, a real status-color/typographic hierarchy) strengthens
the custom portal rather than relitigating the build-vs-Grafana question. The research's Top-20
metric inventory remains the right backlog for the data-viz work in Wave 2.
