# Portal Pulse Redesign — Design Spec

**Date:** 2026-07-10 · **Status:** approved-pending-review · **Author:** operator + Claude session
**Scope decisions locked with operator:** full per-page relayout · verdict-first + dense-below for workhorse pages · system-first wave rollout

## 1 · Goal

Restyle and relayout the entire ops dashboard (22 pages + shell) into the visual language shipped
with the Pulse flagship (PR #1260/#1261/#1262), which the operator identified as having a high
usability index: info-viz over prose, verdict-first hierarchy, honest color semantics, deliberate
spacing and typography. The redesign is **presentation-only**: zero endpoint, data-semantics, or
measurement changes. Every page keeps its data, actions, and slugs; it changes what the eye meets.

This is a *design-system extraction*, not a rewrite: `portal.css` already carries a token layer and
shared component classes consumed by all pages, and 19/22 pages render through the shared widget
library (`W.StatCard`, `W.DenseTable`). Pulse's language gets promoted into that shared layer, then
pages migrate wave by wave.

## 2 · The design language (Wave 0 codifies this)

### 2.1 Color law — semantic, scarce, honest

| Token | Hex | Meaning — and ONLY this meaning |
|---|---|---|
| `--live` (cyan) | `#3DD9C6` | healthy / live / working — the everyday "good" |
| `--accrue` (amber) | `#E8A33D` | accruing / immature / warn — "not ripe yet", never "danger" |
| `--warn` (orange) | `#E8713D` | needs attention this shift — degraded, stale-beyond-grace, approaching a limit. Always a labeled pill, never color-alone |
| `--breach` (red) | `#E5534B` | breach ONLY — halts, kills, tripped limits, measurement FAIL. Never decoration, never informational, never an action button |
| `--confirmed` (green) | `#2BD97C` | RESERVED: live-confirmed money and passed live-validation gates. Scarcity is the point (ADR-021 honesty as color) |
| `--pnl-up` / `--pnl-down` | `#2BD97C` / `#E5534B` | DIGITS ONLY: signed money/percent direction on numbers. Never a pill, chip, or fill — form carries the confirmed-green distinction |
| `--ink` / `--muted` / `--faint` | `#d0d0d8` / `#8b93a3` / `#5a6472` | neutral text ladder on `#0a0a0e` ground |

Legacy tokens (`--green`, `--red`, `--amber`, `--blue`) remain as aliases during migration so
unmigrated pages do not shift; they are removed in the final cleanup PR.

Derived rules:
- **Maturity drives color, not the metric.** An immature bad metric renders amber (accruing), not
  red — the Pulse mlb rule (IC −0.073 below trigger but n=20<30 ⇒ amber), implemented once in the
  shared pill/tile logic.
- **Accruing ≠ warn (cry-wolf guard, panel 2026-07-11).** `--accrue` marks *expected* immaturity and
  always renders form-paired with its maturity rail / `n/N` count; `--warn` marks
  needs-attention-this-shift and always renders as a labeled pill. In an ADR-021 world much of the
  portal is legitimately accruing — hue + form separation keeps amber sprawl from burying a real warning.
- **Directional money is not status.** Signed P&L digits use `--pnl-up`/`--pnl-down` (trading
  instinct preserved); a green *pill or fill* still means only live-confirmed.
- **Color is never the sole signal.** Every status pill carries a text label; confirmed-green
  additionally carries a distinct glyph (`✓$`). Cyan/green are near-identical under deuteranopia —
  form redundancy is mandatory, not optional.
- **Action buttons are never red at rest.** Destructive controls (`halt`/`deny`) render neutral;
  the *confirm* step carries the red border + explicit label ("confirm halt").
- **A tripped gate is a breach.** Staleness/feature-health that actually trips a gate renders red;
  staleness within grace renders `--warn` or `--accrue` by cadence.
- Registry `production` is not a live-validation claim (ADR-021) ⇒ production pills are cyan, not green.

### 2.2 Typography

- Mono (`JetBrains Mono`, `tnum`) carries all data, verdicts, eyebrows, big numbers. UI face for prose/captions only.
- Type scale adds three deliberate jumps above the existing 10.5/11/12px ladder:
  `--fs-big` 28–34px (big-number), `--fs-verdict` 20px (hero verdict), `--fs-section` 13px uppercase +tracking (eyebrows).
- Hierarchy through size contrast, not weight soup.

### 2.3 Spacing rhythm

Sections breathe (24–32px between eyebrow bands), cards padded 14–16px, **data inside cards stays
dense** (18px table rows). Density where you scan, air where you orient.

### 2.4 Component vocabulary (all shared, Wave 0)

verdict hero · numbered eyebrow (`1 · SECTION — subtitle question`) · tile · status pill
(`ok/warn/fail/mute/accruing`) · sparkline · maturity rail (`n/N` accrual) · big-number stat ·
money card (ghosted-paper vs real vs reserved-green) · Pulse-skinned dense table · shared
`W.Empty` / `W.Error` / `W.Freshness` (age→color chip) / `W.Tooltip` (truncated-cell full value) —
explicit empty-state and error-state renders everywhere (see §5 audit blind spot).

### 2.5 Interaction states (panel addition 2026-07-11)

Every interactive component defines: hover (`--row-hover` step), focus-visible (`--focus-ring`:
2px solid cyan outline, 2px offset — visible on the dark ground), active/pressed, disabled
(opacity .45, no pointer). Table rows get hover highlight + keyboard row focus. Destructive
pattern per §2.1: neutral at rest → red-bordered explicit confirm.

### 2.6 Motion & data-update choreography

Tokens: `--t-fast` 120ms (hover/focus) · `--t-data` 250ms (value transitions) · mount = 0 (no
entrance animation). Poll updates never shift layout; a changed value flashes its cell background
(cyan-tinted, never green) fading ~300ms; a breach pill may pulse once on appearance. All motion
suppressed under `prefers-reduced-motion`.

### 2.7 Formatting contract

- **Numbers:** the existing `App.fmtUSD/fmtUSDDelta/fmtPct/fmtAge` are the single source — extend,
  never fork. Numerics right-aligned in tables, `tnum` everywhere, signed values always signed.
- **Time:** timestamps render absolute in NY-market time; staleness/ages render relative
  (`fmtAge`) with the absolute in `title`. Never a raw ISO string in UI text.
- **Truncation:** ids/hashes middle-truncate (`abcd…1234`) with tooltip full value; payload JSON is
  never rendered raw — parse and summarize (the chatops rule).

### 2.8 Layering ladder

`--z-base` 0 · `--z-sticky` 100 (table headers) · `--z-dropdown` 200 · `--z-overlay` 300 ·
`--z-modal` 400 · `--z-toast` 500. No magic z-index numbers outside tokens.

## 3 · Page anatomy contract

Four page types (panel-revised 2026-07-11) — the contract is a default with named variants, not a
mandate forced onto every surface:

- **Verdict page** (default, most pages): ONE question in the hero → numbered eyebrow sections →
  detail. `verdict hero → 1 · [primary] → 2 · [secondary] → ops/detail strip`.
- **Composite-verdict page** (futures, risk, cicd): the hero shows one rollup verdict plus a row of
  2–4 sub-check pills; sections unpack each check.
- **Queue/control page** (chatops, settings, recommendations): the hero is the pending-action count
  + primary state ("3 awaiting verdict · 0 stuck"); controls lead, prose trails. Auth state lives
  in a shell badge, never a page hero.
- **Feed page** (synthesis, audit): a compact verdict strip (freshness / zero-events) + the
  feed/log dominates; numbered sections optional. Lesson prose may use the UI face — the one
  sanctioned non-mono data surface.

Rules that bind all four:
- **Static numbering.** An empty section renders its `W.Empty` state — sections below it never
  renumber (spatial memory is an operator asset).
- **Rollup-vs-exception** with teeth: N-row status listings compress to a rollup + exceptions,
  severity-ordered with a magnitude hint ("stale: UW Dark Pool · 1.6d"), full table one disclosure
  away. **Auto-invert:** when exceptions exceed 25% of N (or 5 items), the section renders the full
  grouped table inline — never hide blast radius behind a click during an incident.
- Dense tables live inside numbered sections, Pulse-skinned but scannable (18px rows).

The per-page hero questions and data sources (all computable from existing fetches — verified
against every page's current endpoints) are in **Appendix A**.

## 4 · Architecture — what lands where

### Wave 0 — the design system (one PR)

| Artifact | Content |
|---|---|
| `css/portal.css` | new tokens (§2.1–2.3) + component classes (hero, eyebrow, tile, pill, rail, big-number, money card) + Pulse skin for `.widget`, `.badge/.pill`, `table.dense`; legacy tokens aliased |
| `js/widgets/dom.js` | shared `el()` / `svgEl()` (extracted from pulse.html) |
| `js/widgets/spark.js` | shared `sparkline()` + `rail()` (extracted from pulse.html) |
| `js/widgets/stat-card.js`, `table.js` | Pulse skin — propagates to the 19 consuming pages |
| `index.html` shell | sidebar/topbar reskin: eyebrow-style group labels, active states, spacing |
| `pages/pulse.html` | refactored to consume the shared system (dogfood; deletes local copies) |

**Wave-0 blast-radius rules (panel addition 2026-07-11):** Wave 0 is additive-first — new
tokens/classes/components land alongside legacy. Restyling of legacy shared classes
(`.widget`/`.badge`/`table.dense`) is color-and-type only, **zero geometry changes** (padding, row
height, box metrics), so unmigrated layouts cannot break. At Wave-0 deploy, screenshot-diff all 22
pages against the pre-Wave-0 baseline and triage before Wave 1 starts. After Wave 0 merges, the
shared-component API freezes: any later shared change is its own PR + full-portal screenshot
regression, never smuggled into a page PR. Unmigrated pages self-identify with a muted `pre-pulse`
chip beside the page title (one shared line in `navigate()`, removed per page as waves land).
Rollback path: each page is one PR — `git revert` + redeploy, minutes.

### Waves 1–4 — page migration recipe (one PR per page)

1. Verdict hero from the page's Appendix-A question + existing data.
2. Sections renumbered under eyebrows; rollup-vs-exception compression where flagged.
3. Color-law remap (Appendix A lists each page's violations).
4. innerHTML → DOM-builder conversion (each page shrinks the `check_innerhtml_escapes` 18-entry
   grandfather baseline; never grows it).
5. Preserve verbatim: all action flows (62 catalogued across pages: halt/approve/deny/filter/settings
   POSTs), poll-teardown mount-element IDs, keyboard chords, boot-composite usage, honesty captions
   (display-only banners, expected-by-chance, >100% conversion caveats — these become *styled*
   first-class UI, not prose walls).
6. Explicit empty-state and error-state renders (never a silently blank section).

### Wave assignment

| Wave | Pages | Note |
|---|---|---|
| 0 | design system + shell + pulse refactor | everything else builds on it |
| 1 · story | live, tomorrow, risk, promotion | highest-traffic verdict pages; live is `high` complexity (16 endpoints, WS) |
| 2 · money | festina, paper-trading, positions, futures, strategies, recommendations | honest-money split language |
| 3 · workhorse | cicd, prs, chatops, sports, markets | verdict-hero + dense-below; cicd and chatops are `high` complexity |
| 4 · long tail | models, audit, risk-lens, alpha-health, paper-soak, synthesis, settings | mostly `low` complexity |

Per-wave loop (the Pulse loop): worktree agents build (push/PR/merge stays with the controller) →
`just pre-push` → panel review per PR → `safe-merge` → gmk deploy → **browser screenshot verify every
migrated page** → visual-audit `--write-baseline` re-baseline.

## 5 · Guardrails & constraints

- **Presentation-only, enforced.** No endpoint changes, no route changes, no data-semantics changes.
  The ADR-021 measurement surfaces and the 2026-08-19 pre-registered decision protocol are untouched.
- Page slugs, nav anchors, `G_PAGE_KEYS` chords unchanged ⇒ `check_portal_pages_drift` and the
  OpenAPI-drift gate stay green by construction.
- innerHTML lint baseline is a ratchet: migrations only shrink it.
- Visual-audit blind spot (found 2026-07-10): the hourly audit classifies a page whose sections
  render empty as "ok" (it only sees JS/network errors). Redesigned pages therefore must render
  explicit empty/error states; a follow-up may add content assertions to the audit.
- Accessibility: focus states on all interactive elements (§2.5), `prefers-reduced-motion`
  honoured (already in the skeleton loader), contrast ≥ WCAG AA for `--muted` on ground, and the
  §2.1 color-never-sole-signal mandate (labels/glyphs on every pill).
- Each page PR body includes that page's Appendix-A action-flow checklist, each flow verified
  post-migration; panel review checks the checklist against the diff.

## 6 · Inspection findings (2026-07-10 traversal — 22 pages live on gmk + 22 code briefs)

Portal-wide consistency defects the redesign fixes:
- **Green overload**: ARMED ×17 (strategies, settings), fresh ×16 (paper-trading), health/severity
  chips (tomorrow, alpha-health), production pills (models), `$0.00` columns (festina), configured
  capital (futures).
- **Red misuse**: informational VaR/stress with no limit shown (risk), `LIVE` game labels (sports),
  `RISK_CHECK ✗` normal-operation rows (audit), per-row reconcile ages (positions), weekly-timer
  `INACTIVE` (markets), red action buttons (everywhere).
- **Flat stat strips**: 5–6 equal boxes, no verdict, on nearly every page.
- **Rollup failures**: full-row status listings where a rollup + exceptions carries the story.
- **Raw payloads**: chatops renders truncated raw JSON as cell text.

Gems kept and promoted: risk's equity-curve small-multiples, festina's verdict-distribution bar +
conviction histogram + question-phrased headers, alpha-health's rolling-IC chart with ADR-002
trigger line, models' filter chips, promotion's expected-by-chance stat.

**Production defects found (addressed by their waves):**
1. **cicd blank-during-load** (corrected diagnosis): the page is not broken — its boot `await`s the
   single slow `/api/portal/cicd` composite (server-side `gh` CLI shell-outs) with no loading state,
   so all section bodies render blank until the payload lands (this is what the traversal captured).
   Same class as Pulse's 19s funnel (#1261). The §4 recipe's explicit loading/empty states fix it in
   its Wave 3 PR; no data bug exists.
2. **Ghost-book filter gap**: #1254 filtered `*settled_contracts` mirrors on the live page only;
   paper-trading still lists `weather_v2_settled_contracts` (fold into its Wave 2 PR or fix standalone).

## 7 · Out of scope

- Backend/perf work (e.g. the 19s `crypto-flywheel` endpoint — separate follow-up).
- New data or endpoints; mobile-first layouts (responsive behavior preserved, not redesigned).
- Auth, RBAC, Cloudflare surface.
- The deprecated `/api/architect/*` backend.

---

# Appendix A · Per-page briefs

Distilled from the 22-agent code audit (2026-07-10). Each brief: the hero question (grounded in
data the page already fetches), info-viz opportunities, and hazards to preserve.

### alpha-health  ·  447 loc  ·  complexity: medium

**Hero answers:** Is any domain's alpha generation stagnating (red/yellow stagnation) or has any tracked domain breached the ADR-002 rolling Rank IC < 0.08 revisit trigger?

**Hero data (existing):** /api/portal/domain-health (domains[].severity, stagnation_score) for the stagnation half; /api/portal/rolling-ic?days=365 (domains[].below_trigger_now, latest_rank_ic, adr_002_trigger) for the trigger half — both already fetched on boot. The current title badges (NR/NY count + conversion %) are the proto-verdict.

**Info-viz:**
- Verdict hero: big-number stat from domain-health redCount/yellowCount + a single status pill (red count>0 = breach-red; else yellow = amber; else cyan) — data already computed at lines 134-139
- Stagnation Score column (stagnation_score 0-1, thresholds 0.75/0.50) → maturity-rail-style horizontal bar per row instead of a bare 3-decimal number
- Discovery funnel stages → a proper funnel/bar infoviz: stage counts + drop_offs ratios already fetched together; the two side-by-side tables could collapse into one bar-with-conversion-labels widget
- Rolling-IC side table Latest column → per-domain sparkline() from domains[].series (rank_ic points already fetched for the chart; the side table drops them)
**Preserve / hazards:**
- 30s setInterval polling with self-teardown keyed on document.getElementById('alpha-stagnation-mount') existing (lines 422-434) — the new layout MUST keep an element with that exact id or the poll never self-cancels (leak) or cancels immediately
- No boot-composite endpoint: page fires 3 individual XHRs on boot; #1062 pattern (/api/portal/{live,festina,tomorrow}) doesn't cover alpha-health, so migration must preserve the 3 direct fetches
- Hand-rolled inline SVG chart (lines 256-336) with domain-specific semantics: RPS domains deliberately EXCLUDED from the IC axis (lower-is-better inversion guard, lines 229-239) — replacing with a shared LineChart must preserve that exclusion
- Color-law conflicts to resolve: current 'badge good' (green) used for non-money states (stagnation green severity, 'above trigger') — redesign law reserves green for live-confirmed money; and 'below trigger' red is a genuine breach so stays red, but yellow stagnation must map to amber not red
- DenseTable severity column uses an HTML-string render callback with ${App.escapeHtml(...)} (line 121) — the innerHTML lint only accepts that inline form; new widgets must use DOM construction

### audit  ·  242 loc  ·  complexity: low

**Hero answers:** Did any compliance-critical event (kill-switch trip, operator override, blocked risk check, rejected order) occur in the summary window?

**Info-viz:**
- Verdict hero big-number/pill from summary fields: kill_switches, overrides, blocked_risk_checks, rejected_orders — all-zero = neutral/healthy verdict; any kill = red-worthy (a genuine breach page, unlike most)
- by_event_type dict (already fetched, sorted desc) could render as a proportional bar / mini distribution instead of the 'top 3 as text' delta string on the EVENT KINDS tile
- blocked_risk_checks_by_reason dict is fetched but only its first key is shown — a small reason-breakdown list or stacked pill row adds signal at zero backend cost
- window_covered span + archives_scanned already power a note line — could become a coverage rail showing how much of the 24h/7d window has data (measurement-honesty visual)
**Preserve / hazards:**
- Filter form → run() re-query flow: 5 inputs + checkbox + Apply button click handler must survive the reskin (no POST, but interactive re-fetch)
- 24h/7d window select change handler triggers runSummary() independently of table filters — two decoupled data scopes (strip vs table) that must stay visually distinguished; the current caption text documents this ('tiles above use the summary window')
- Default-filter semantics embedded in JS: MARKET_SNAPSHOT excluded unless an event_type or overrides filter is set (line 85) — presentation migration must not touch this query-building logic
- Loading-skeleton behavior (App.renderLoading per tile, skeletons persist on summary error rather than blanking) is a deliberate P2 fix — new StatCard skin must preserve it
- DenseTable custom cell renderers return HTML strings (innerHTML-style) incl. title-attr JSON dump on the details column — repo lint (check_innerhtml_escapes.py) prefers DOM construction for new widgets

### chatops  ·  1001 loc  ·  complexity: high

**Hero answers:** Is anything awaiting my verdict right now — and has anything actionable been stuck pending or expired unactioned?

**Hero data (existing):** /api/portal/chatops/actions?status=pending (pending count, kind breakdown, requested_at → stuck>5m) + status=recent (actionable-kind expired count, HALTs within 24h) — all already computed in renderStrip/renderRecent

**Info-viz:**
- Verdict hero big-number: pending count + stuck>5m as the dominant signal — data already computed in renderStrip from status=pending (requested_at ages); pending>0 = amber, stuck>0 = attention (but per color law, stuck is a warn not a breach — amber unless a HALT is stuck)
- Status pills for the action status badge column (pending/confirmed/denied/expired/consumed) in Recent Verdicts/Alerts — currently a raw class-suffixed <span class="badge {status}">; maps cleanly to pill(ok/warn/fail/mute): confirmed=cyan, expired-actionable=amber, denied=grey, consumed=mute
- 24h-by-kind matrix → heat-shaded mini-grid or per-kind sparkbars; counts already computed client-side from status=recent rows (requested_at timestamps exist, so a per-kind 24h sparkline binned hourly is possible from the same fetch)
- AUTO-RESOLVED % StatCard → small donut/fraction bar (consumed/resolved from status=recent, already computed)
**Preserve / hazards:**
- POST action flows: Approve/Deny per pending row via W.ActionPanel.callApi to /chatops/actions/{id}/resolve with actor from localStorage('sibyl-actor') + confirm() dialog — must survive redesign intact
- Scraper 'Run Now' POST to /chatops/scrapers/{source}/run (rate-limited 1/5min) + 'View' opens a window.open popup that document.write()s a detached page pulling /static/css/portal.css — cross-file styling dep
- WebSocket live updates: App.on('chat_action_state_change') and App.on('scrape_completed') re-invoke individual loaders; wsHandlerRegistered flag guards double-registration but handlers are NEVER unregistered on page teardown
- 30s polling loop with self-teardown keyed on document.getElementById('chatops-pending-mount') existing — renaming/removing that mount id breaks poll teardown and leaks the interval
- Boot-composite dependency: /api/portal/chatops/overview fans 9 sections with per-section soft-fallback to individual loaders; render functions must keep accepting BOTH composite payloads and standalone responses (digests body-omitted in composite → lazy fillDigestBody on <details> toggle)

### cicd  ·  980 loc  ·  complexity: high

**Hero answers:** (composite-verdict variant, panel-trimmed) Is main green right now — and if not, which workflow broke it? Runner-pool health demotes to section 1.

**Info-viz:**
- Verdict hero: main-green status + last main run (recent_runs filtered headBranch==main, skipping skipped/cancelled) already computed in bootStrip — promote to a big-number/status-pill hero with the workflow name + relative age
- Queue-wait p95 (queue_stats.p95_s, sampled_jobs/sampled_runs) → big-number stat with threshold pill; already color-thresholded <30s/<2min/>2min
- hourly_buckets (24h success/fail/in_flight/runs per hour) → an actual sparkline or keep the heatmap under Pulse skin; data already server-computed
- workflow_stats.recent_durations_ms + recent_conclusions → replace unicode-block spans with the shared sparkline() component (per-workflow duration sparkline w/ failure dots), plus p95 as inline stat
**Preserve / hazards:**
- 30s setInterval poll (module-scoped _cicdRefreshId) with self-teardown via DOM presence check of #cicd-strip — hero/section renames must keep or replace that sentinel element or the poll leaks/stops
- Post-await nav-away guard re-checks #cicd-strip before rendering (documented TypeError regression) — same sentinel dependency
- Poll tick is suppressed while the modal is open (checks .open class on #cicd-modal-backdrop)
- Drill modal: bootModal one-time wiring (_wired flag), Escape keydown handler attached to document (never removed — global listener across page navs), backdrop click-to-close, aria-hidden toggling
- POST action flow: Re-run-failed-jobs button in modal → /api/portal/cicd/run/{id}/rerun-failed, ADMIN RBAC 403 path, optimistic button-state machine with 4s reset

### festina  ·  1105 loc  ·  complexity: medium

**Hero answers:** (panel-revised) Did the weekly conviction composite fire on cadence this week? Since-inception shadow P&L demotes to the section-1 big-number.

**Hero data (existing):** /api/portal/festina composite: `details.staleness.{is_stale,age_days,threshold_days,probe_error}` + `details.latest.{run_id,run_at,n_tickers}` for cadence, and `shadow_pnl.{profitable,cumulative_excess_cents,n_rows,series}` for the money half — all already fetched in one round-trip by bootComposite()

**Info-viz:**
- Verdict hero: fuse staleness (details.staleness) + shadow_pnl.profitable/cumulative_excess_cents into one big-number + status-pill verdict — both already arrive in the single /api/portal/festina composite fetch
- P&L sparkline already exists (shadow_pnl.series cumulative_pnl_cents fed to StatCard sparkData) — promote to a proper sparkline() in a money card; note color law: shadow/paper P&L is NOT live-confirmed money, so green is questionable — amber/cyan candidates
- Maturity rail for the sources table: 'empirical column populates ~90d after 1st run' — n_periods/refit_at per source already in payload; render maturity instead of muted em-dashes
- Maturity rail for the ES Bates soak: 7-day soak gate per runbook, file_mtime + es_enabled already fetched — replace the prose 'soak pending' hint
**Preserve / hazards:**
- Composite-boot dependency with per-section fallback: bootComposite() fetches /api/portal/festina, dispatches details+shadow_pnl, and on section error/missing falls back to standalone loadDetails()/loadShadowPnl() — this fallback lattice must survive the migration intact (CLAUDE.md: boot-composite endpoints, #1062)
- Mixed render styles: DenseTable cell renderers and bootVerdicts/bootEsStressSoak/empty-state hints use innerHTML string templates while dx-outputs/conviction histogram are strict DOM/SVG builders specifically to satisfy check_innerhtml_escapes.py (lint only accepts inline ${App.escapeHtml(...)}); new widgets must be DOM-built per feedback_innerhtml_escape_lint_inline_only
- Hand-built SVG conviction histogram with computed gate-line x-position — no shared chart widget; needs porting to shared components or careful reskin
- W.LineChart threshold-line usage (ADR-002 0.08 trigger) — redesigned chart component must support threshold overlays
- Conditional visibility logic: overdue banner (display toggled from staleness probe, deliberately quiet on probe_error), movers widget hidden when no prev_run_id, ES-soak 3-state render (error / es_enabled=false hint / data) — semantic states an operator relies on

### futures  ·  325 loc  ·  complexity: low

**Hero answers:** (composite-verdict variant) Is the futures overlay honest and operational right now? — one rollup verdict + four sub-check pills: real prices · live TSMOM · hedge sized · no roll ≤3d.

**Hero data (existing):** /api/portal/futures — positions[].synthetic_pricing (honesty flag), tsmom.status + tsmom.ts (signal freshness), beta_hedge.status + target_hedge_quantity (hedge sized), min(roll_calendar[].days_to_roll) (roll imminence), allocation.realized_open_contracts

**Info-viz:**
- Verdict hero pill from positions[].synthetic_pricing — the synthetic-50c warning is the single most load-bearing honesty signal on the page; today it's a tiny 11px amber text note, should be a status pill (accruing/warn) in the hero
- Big-number stat for beta_hedge.target_hedge_quantity (target short contracts) — currently buried in a <strong> inside a key/value table; it is the actuation output of the whole hedge widget
- Roll-calendar days_to_roll already has a 3/14-day color ladder (neg/warn/pos classes) — replace with status pills + a mini maturity-rail-style countdown bar per root; note current 'pos' green violates the color law (roll distance is neutral/healthy, should be cyan/grey, green reserved for money)
- Direction badges in TSMOM table (sig.direction long/short/flat) — map to signed pills instead of generic .badge; tsmom_return (%) is already fetched and could color-carry the sign
**Preserve / hazards:**
- 60s setInterval poll with a self-teardown pattern (clears timer when #futures-positions-mount disappears from DOM) — redesign must keep a mount-node the teardown check can find, or replace the teardown mechanism
- Renders almost entirely via innerHTML template strings with inline ${App.escapeHtml(...)} — the innerHTML-escape lint only matches that literal inline pattern (see comment at lines 180-185); migrating to el()/svgEl() DOM builders is fine, but any remaining innerHTML must keep inline escapes
- Subtitle is DOM-mutated from live data (enabled_roots drives #futures-subtitle, FUT-1 audit invariant) — hero redesign must preserve the 'subtitle can't drift from config' behavior
- Three-way state machines per section (writer_not_wired / error / data) for beta_hedge and tsmom, plus empty-state prose for positions and roll_calendar — all four fallback branches need Pulse equivalents
- Synthetic-pricing note toggles both header text and per-cell rendering (avg_entry shows em-dash with tooltip when synthetic) — data-semantics must survive the reskin

### live  ·  747 loc  ·  complexity: high

**Hero answers:** Is the book making money and trading cleanly right now — total NAV / day P&L with zero active halts and all risk gates OK?

**Hero data (existing):** /api/portal/live composite: nav.total_nav_cents + nav.day_pnl_cents + nav.curve (sparkline), risk.kill_switches[].active count, halts_active.halts[], units_failed.units[], risk_gates.layers[].status — all already fetched in one round-trip by bootComposite()

**Info-viz:**
- NAV sparkline already exists (navData.curve → StatCard sparkData) — upgrade to shared sparkline() in a money-card hero; day_pnl_cents/realized_pnl_cents qualify for money cards (GREEN only if live-confirmed — note NAV is paper+live mixed, paper_equity_cents vs live_cash_cents+live_value_cents are separately available for honest cyan/green split)
- Book age badges in 'What's trading' (age_s per book, hand-rolled green/amber/red bg colors) → status pill(ok/warn/mute) + the <1h/<24h/stale buckets map directly onto a maturity rail per book
- Risk gates tiles (layers[].status ok|tripped|no-data + trips_recent + last_trip_ts) → status pills; last_trip age is a natural 'time since breach' mute stat; tripped=red is the legit BREACH color
- Data-freshness heartbeats (age_s vs warn_threshold_s, cadence_label, states fresh/warn/stale/missing/writer-empty) → maturity-rail / pill grid; color law fits exactly (stale=red only when truly breached, warn=amber)
**Preserve / hazards:**
- W.LiveFeed websocket mount (bootTape) for the fills tape — live-updating, outside the composite; must survive re-skin
- App.on('kill_switch_change') WS event handler stored on App.pages.live._ksHandler; teardown() must keep clearing it plus BOTH 30s intervals (_healthTimer, _recsTimer) with visibilitychange guards — timer/listener leak risk if the migration drops the named-reference pattern
- POST action flows: 'clear' halt buttons (ActionPanel.confirm → /api/portal/clear-killswitch → re-boot health+stats) and approve/reject recommendation buttons (→ /api/portal/approve-rec)
- Global window.__sibylApprove / window.__sibylReject functions wired via inline onclick strings inside DenseTable render callbacks — fragile pattern to preserve or replace carefully
- Boot-composite dependency (#1062): bootComposite() fans /api/portal/live into 10 pure renderXxx() with per-section {error}/missing-key fallback to individual loadXxx(); redesign must keep the render/load split so both paths hit the same renderer

### markets  ·  183 loc  ·  complexity: low

**Hero answers:** Is every data source feeding the models fresh right now — and if not, how many are stale/missing and in which domains?

**Info-viz:**
- Verdict hero big-number: count of stale + missing sources over total, computed client-side from /api/data-freshness rows already held in `allFreshness` (each row has `stale`, `state`, `exists`)
- Per-tab stale-count badges on the domain tab bar — the same `allFreshness` path/label data the filter already uses can pre-compute a per-domain stale count so the operator sees WHERE the rot is before clicking
- Status pill for the equities ingest timer: `timer_active` boolean → pill(ok/fail) replacing the hand-rolled <span class=pos/neg>; `next_trigger` as sub-label
- Status pills for options proxy: `proxy_mode` (live=warn per current code), `service_active`, and `pending_orders` count — all fields already in /api/options/status
**Preserve / hazards:**
- Color-law conflict: current `fresh` class reads green; redesign reserves green for live-confirmed money/passed gates — freshness healthy must become cyan, and `warn`/`stale` must map amber/red without changing the server-computed `state` semantics (fresh/warn/stale/writer-empty/missing) or the conditional-IPC amber rule (missing conditional file = warn, NOT red)
- Tab click handlers are attached inside App.pages.markets() with no teardown — re-entering the page re-binds listeners on the same static DOM nodes; a rewrite that rebuilds the tab bar must preserve/replace this idiom carefully
- Server field fallback chains are load-bearing: `state` falls back to legacy stale/age classification for older servers; names fall back label→name→path (freshness) and file→name→path (IPC); age falls back age_seconds→age_s — presentation-only migration must keep all fallbacks
- Per-source `warn_threshold_s` / `options_data_warn_threshold_s` server thresholds (not hardcoded) were explicit audit fixes (2026-05-01, options 900s-writer flicker) — do not reintroduce hardcoded thresholds
- A11Y-STATTILE-04: role=group + aria-label on every heartbeat cell must survive the reskin

### models  ·  327 loc  ·  complexity: low

**Hero answers:** Is the production model fleet fresh and gate-passing — i.e. how many models are live-in-trader and how stale is the oldest one?

**Info-viz:**
- Verdict hero from existing data: production count + oldestProdAge (computed from /api/models trained_at) already drive warn/neg thresholds (90d/180d) — perfect big-number + status pill hero, zero new fetches.
- Maturity rail per production model: trained_at age vs the 90/180d thresholds is currently just a valueClass on one StatCard; a per-row age rail (or age bar in the Trained column) would show the whole fleet's staleness at a glance.
- Status pills: the raw `<span class="pill ${status}">` in both tables maps 1:1 to the shared status pill (production→cyan/live, shadow_production→accruing/amber, experimental→mute, deprecated→grey; NEVER green — these are training metrics, not live-confirmed).
- Gate-evidence cell (training-status table): ev.status / rank_ic / rank_ic_ir / n_windows is a text mash today — split into a pass/fail pill + two small numbers; n_windows is a natural maturity input (low windows ⇒ amber regardless of IC).
**Preserve / hazards:**
- Chip click handlers are attached inside App.pages.models on every page entry with no teardown — SPA re-navigation stacks duplicate listeners; a redesign that rebuilds chips must not reintroduce/keep this leak (chip textContent is also mutated in-place with a regex strip, fragile if markup changes).
- Module-level closure state (allModels, filter) persists across page visits — filter selection survives navigation; changing to per-mount state alters behavior.
- Default sort is a deliberate P1 fix (production tier first, then trained_at desc) so page 1 isn't 50 crypto experimental rows — must be preserved exactly.
- Metric-aware column logic (isRanker heuristic on rank_ic presence, model_type fallback chain incl. dl_expert tag and domain-based defaults) encodes several past bug fixes (models-metric-cols-unsortable, models-type-dashes) — semantics must survive the reskin, incl. custom sortKey functions.
- innerHTML-string cell renderers everywhere; the innerHTML-escape lint only accepts inline ${App.escapeHtml(...)} — new widgets should move to DOM construction (el()) per the lint memory.

### paper-soak  ·  359 loc  ·  complexity: low

**Hero answers:** (panel-inverted, per ADR-021) Can I trust the measurement pipeline right now? — then, given that trust: is any domain ADR-004 promotion-ready? An untrusted pipeline makes the promotion answer meaningless, so trust gates the verdict.

**Hero data (existing):** /api/portal/paper_soak → domains[].gate_verdict (READY / READY_FOR_APPROVAL count, already computed in loadSoak's readyCount), cross-checked with /api/portal/measurement-health → top-level `status` (pass/warn/fail) for the trust caveat

**Info-viz:**
- Verdict hero big-number: count of READY/READY_FOR_APPROVAL domains (already computed as readyCount from paper_soak domains[].gate_verdict) with a status pill for measurement-health overall status alongside — 'N ready · measurement PASS/WARN'
- Maturity rail per domain replacing the two separate progress bars: days_elapsed/days_target and settlement_events/events_target already exist per row — a single dual-track maturity rail per domain row (or a compact per-domain rail strip above the table) reads far better than two inline bar-divs; maturity (immature = amber) matches the color law exactly, since the current progressCell paints <50% as 'bad' (red) which VIOLATES the red=BREACH-only rule
- Coverage funnel: recorded/settled/open counts per domain already fetched (data.coverage) — render as a tiny horizontal stacked bar (settled | open | aged-open) per row instead of four numeric columns, with aged-open in red only when the status check actually fails
- Status pill component replaces the ad-hoc badge classes: gate_verdict (READY/WAITING/NOT_IN_SOAK) and measurement check statuses (pass/warn/fail/info) map 1:1 onto ok/warn/fail/mute/accruing pills — NOT_IN_SOAK → mute, WAITING → accruing
**Preserve / hazards:**
- 60s setInterval poll with a DOM-presence teardown hack (clears itself only when #paper-soak-mount disappears on next tick) — migration must preserve or improve teardown; no explicit destroy hook
- All cell rendering is innerHTML string templates returned from DenseTable render callbacks; the repo lint (check_innerhtml_escapes.py) only accepts inline ${App.escapeHtml(...)} — new widgets must be DOM-constructed per the innerHTML-escape lint memory
- Dynamic explainer text is contract-bearing (paper-soak-1/paper-soak-2 honesty fixes documented in comments): explainer must be generated from the payload, never hardcoded; 'no ledger data' muted rendering for not_in_soak/unknown must be preserved as data-semantics honesty, not styling
- Header count badges live INSIDE the page-title line and are mutated by loadSoak — the ready/in-soak/waiting counting logic (READY+READY_FOR_APPROVAL merge, audit F#60) is a semantic fix that must survive the hero redesign
- Cross-page anchor link to #alpha-health in the explainer (SPA hash routing dependency)

### paper-trading  ·  814 loc  ·  complexity: medium

**Hero answers:** Are all paper books alive and writing (state_age_s fresh), un-halted, and what is total NAV / day P&L right now?

**Hero data (existing):** /api/portal/paper_trading — summary.{total_nav_cents, total_day_pnl_cents, n_books, n_books_armed, n_halted} plus per-row state_age_s and kill_switch_active for the stale/halted count; verdict = "N books · M halted · K stale-writers · NAV $X (day ±$Y)"

**Info-viz:**
- Verdict hero big-numbers already computable from /api/portal/paper_trading summary (total NAV, day P&L, armed/halted counts) — replace the flat 6-StatCard strip with hero money card + status pills
- Per-book equity sparklines already exist (r.sparkline array from paper_trading rows) — migrate the local string-template sparkline() to the shared sparkline() component
- state_age_s per book (writer liveness) is a natural maturity-rail / freshness pill: red>1h, amber>15m thresholds already encoded in the render fn
- Ingest-freshness age_s vs warn_threshold_s/threshold_s maps directly onto status pill(ok/warn/fail/mute) — badges already exist as good/warn/bad classes
**Preserve / hazards:**
- 60s polling loop with self-teardown heuristic: setInterval cleared only when #paper-trading-books-mount disappears from DOM — the redesign must keep an equivalent mount-presence teardown or leak timers on page nav
- Click-to-drill modal: delegated click listener on the books mount opens a dynamically-created fixed-position modal (showPositionsDrill) with its own on-demand fetch to /api/portal/positions/ledger, Escape-key document-level keydown handler, and manual removeEventListener cleanup — a document-level listener leak risk if the modal flow is reimplemented
- renderBooks re-attaches the delegated click listener on EVERY 60s re-render (addEventListener inside renderBooks, never removed) — pre-existing listener accumulation bug to not replicate
- Data-shape normalization logic embedded in render fns is load-bearing, not presentation: /api/trades raw-JSONL fill normalization (nested t.data), /api/tournament .leaderboard-vs-array fallback, /api/data-freshness sources/rows/array triple-shape, horizons pnl_history number-vs-object entries — must be preserved verbatim
- Ingest-freshness relevance filter (name-substring whitelist of signal-bearing feeds) is business logic living in the page — keep semantics identical

### positions  ·  336 loc  ·  complexity: low

**Hero answers:** Does the ledger match the brokers — any drift breaches or stale reconciles across the live books right now?

**Hero data (existing):** /api/portal/positions/ledger — summary.drift_breach_count + summary.reconcile_age_s (stale >7200s already computed), plus per-row drift_qty and broker_reconciled_ts for live: accounts; total position count and marked market value from the same response.

**Info-viz:**
- DRIFT BREACHES StatCard → verdict-hero status pill: drift_breach_count + reconcile_age_s already encode ok(0, fresh)/warn(stale >30m)/fail(breach) — red is legitimately BREACH here
- Per-account reconcile-age badge → maturity/freshness rail per account: broker_reconciled_ts exists on every row; the max-age computation (fresh <30m / warn <2h / neg >2h for live books) is already in the header code
- MARKET VALUE card → money card with green reserved for live books only: agg.value/agg.basis/agg.unreal are computed from live-broker-reconciled positions; paper unreal should stay grey/amber per the color law
- Marks-coverage (agg.marked/agg.total) → small progress/coverage bar instead of the ' · N marks pending' text suffix — data is already aggregated in valueAgg()
**Preserve / hazards:**
- 30s polling via setInterval with a DOM-presence teardown check (state.pollTimer cleared when #pos-accounts-mount disappears) — redesign must preserve or replicate this SPA-teardown pattern
- Interactive filter state: account <select> (options rebuilt only when the account set signature changes, to preserve selection) + open-only checkbox both re-trigger loadPositions with query params
- Two chained fetches per refresh: positions/ledger then best-effort /api/portal/balances (fail-soft keeps last-good cash map) — cash is merged into per-account headers
- Dynamic per-account widget construction via DOM builders (not a static layout) — number of sections varies with the account set; live-first sort order (accountRank) is semantic
- innerHTML-escape lint: page deliberately uses DOM construction + textContent for badges/headers to pass check_innerhtml_escapes.py; DenseTable cell renderers use inline ${App.escapeHtml(...)} — new widgets must follow the DOM-construction rule

### promotion  ·  463 loc  ·  complexity: low

**Hero answers:** (panel-revised) Is any shadow challenger ADVISE-READY to promote right now? Expected-by-chance demotes to the mandatory calibration stat leading section 1.

**Hero data (existing):** /api/portal/promotion-candidates: candidates[].headline (ADVISE-READY/ADVISE-HOLD/BLOCK counts) + familywise.expected_false_passes / n_challengers / confidence / note — exactly what the current 4-card stat strip computes client-side today.

**Info-viz:**
- Verdict hero big-number: ADVISE-READY count with cyan/green-when-passed treatment, computed from candidates[].headline — replaces the undifferentiated 4-StatCard strip
- Maturity rail per candidate card: live.n_matched vs frozen_thresholds.min_n and superiority_n — the exact 'is the sample mature yet' data is already in every candidate (low_sample flag too); today it's three disconnected text KV cells
- Status pills for candidate headline (ADVISE-READY=green-passed, ADVISE-HOLD=amber, BLOCK=red) and for gate-table live.decision (pass/fail/insufficient) — currently generic badge classes pos/neg/warn, and 'insufficient/deferred' should be amber-accruing not warn-red per the maturity law
- Paired Δ with CI as a tiny CI whisker/interval glyph instead of the text '0.0123 [lo, hi]' — live.mean_delta + delta_ci_low/high (cards) and live.delta + live.ci (gate table) already carry both bounds
**Preserve / hazards:**
- 60s setInterval poll (state.pollTimer) with DIY teardown: interval self-clears when #promo-candidates-mount disappears — redesign must preserve equivalent teardown or renaming mount IDs leaks the timer
- startPolling drives TWO loaders (load + loadGates) — the page has no boot-composite endpoint; it makes 2 XHRs on entry and 2 per poll tick
- DenseTable column render callbacks return raw HTML strings (must keep inline ${App.escapeHtml(...)} pattern or the check_innerhtml_escapes.py lint fails; new widgets should use DOM construction)
- Badge title attributes carry hover tooltips (live.error, live.reason) — the gate table's failure reasons are ONLY surfaced via title; a pill component must preserve tooltip affordance
- Color-law conflicts baked into class logic: 'ADVISE-READY' maps to pos(green) — under the new law green is reserved for passed gates so this survives, but decisionClass maps 'insufficient/deferred/no pre-registration' to warn and unknown/error to neg(red); redesign must remap immature states to amber-accruing without changing semantics

### prs  ·  459 loc  ·  complexity: medium

**Hero answers:** Is the PR fleet clear to merge — how many open PRs are green + mergeable right now, and is anything red or conflicting blocking the pipeline?

**Hero data (existing):** /api/portal/prs → summary.{open_count, ci_green, ci_red, ci_pending, mergeable_clean, mergeable_blocked, stale_count, drafts_count} plus per-row prs[].mergeable tri-state; all already fetched in one payload by loadAndRender()

**Info-viz:**
- Verdict hero big-number: mergeable_clean vs open_count from summary (e.g. '3 of 12 mergeable now') with a red callout only when ci_red>0 or mergeable_blocked>0 — all fields already in /api/portal/prs summary
- CI rollup as a segmented stacked bar (green/red/pending) instead of the 'x/y' StatCard text — summary.ci_green/ci_red/ci_pending already fetched
- Status pill(ok/warn/fail/mute) to replace the ad-hoc glyph+class vocabulary in the CI glyph column, mergeable badge, review column, and modal check/review rows (currently 4 hand-rolled span/class mappings: CI_GLYPH, MERGE_CLS, reviewDecision, check conclusion)
- Draft column → pill('mute','draft') / pill('ok','ready') instead of ⌂/● glyphs (isDraft field per row)
**Preserve / hazards:**
- POST action flow: '↻ Merge if green' button in modal → confirm() dialog → POST /api/portal/prs/{n}/merge, with disabled/Merging…/✓ Merged/✗ Failed button state machine and 1500ms close + 5000ms reset timers — must be preserved exactly, including the canMerge gate (mergeable===MERGEABLE || merge_state==='clean', !isDraft, all checks success/neutral/skipped)
- Modal lifecycle: backdrop._wired idempotency flag, Escape keydown listener registered on document (never removed — a document-level leak the redesign must not multiply), backdrop-click close, aria-hidden toggling
- Polling teardown: 60s setInterval stored in module-level _prsRefreshId, self-cancels when #prs-strip unmounts, and SKIPS refresh while the modal is open (modal.classList.contains('open') guard) — subtle behavior to preserve
- Second lazy fetch: modal does its own GET /api/portal/prs/{n} on row-click with its own error state
- Event delegation: table click handler on #prs-mount root re-attached on every bootTable render (potential stacking on refresh — handler is re-added each loadAndRender cycle onto the same persistent root element; verify when restructuring)

### recommendations  ·  341 loc  ·  complexity: low

**Hero answers:** Do I have fresh, actionable Festina orders to place right now — and how many?

**Hero data (existing):** /api/portal/festina/worklist header: n_actionable (the count), stale + age_hours + run_at (freshness/maturity color), verdict_counts (supporting pill row), positions_age_s (mark freshness caveat)

**Info-viz:**
- Verdict hero big-number: header.n_actionable ('N orders to place') with header.stale/age_hours driving color — data already in the header
- Status pills for verdict_counts (HOLD/WATCH/TRIM/EXIT breakdown currently a text delta string on the SCORED card) — natural pill row
- Maturity/freshness rail for run age (header.age_hours + run_at) and mark age (header.positions_age_s) replacing two StatCards' text deltas — the amber-in-24-36h semantics already exist in code (stale→red, >24h→warn)
- Conviction bar already exists as hand-rolled inline-styled div (convictionBar) — replace with the shared sparkline/bar primitive, keeping the run-range normalization and true numeric label
**Preserve / hazards:**
- Interactive controls: capital + discount inputs and a Recompute button re-fetch with query params (currentParams clamps values) — must preserve wiring and param encoding
- 60s setInterval poll with an implicit teardown: the timer self-clears only when #rec-worklist-mount disappears from the DOM; renaming/removing that mount id breaks teardown and leaks the timer
- Color-law conflict: actionClass() currently colors BUY/ADD green ('pos') — under the new law green is reserved for live-confirmed money; this display-only page's BUYs are not fills, so BUY/ADD likely must become cyan/neutral (a semantic-looking but presentation-only decision to adjudicate)
- convictionBar returns raw HTML strings with inline styles inside DenseTable render callbacks — the innerHTML-escape lint only accepts inline ${App.escapeHtml(...)}; migrating to el()/DOM builders changes how DenseTable cell renderers work
- Errors box is deliberately DOM-constructed (XSS-safe for arbitrary backend text) — keep that property in the redesign

### risk  ·  388 loc  ·  complexity: medium

**Hero answers:** Is any book currently outside its risk envelope — i.e. does worst-case stress loss (max_stress_loss_cents as % of portfolio_value_cents), VaR-95/99, concentration (>20%), or any strategy drawdown (dd_pct > 10%) breach threshold, and is the data fresh enough to trust (data_age_s)?

**Info-viz:**
- Verdict hero big-number: worst stress loss as %NAV — max_stress_loss_cents / portfolio_value_cents with worst_scenario name as label (both already in /api/risk-report); breach-vs-headroom pill from the same fields
- Status pills for the 5 strip stats: concentration_pct already has a 20% warn threshold coded inline (valueClass warn) — convert to shared status pill; VaR cards similarly use ad-hoc neg/muted classes
- Data-freshness maturity rail: series.data_age_s already drives a hand-rolled warn(>1h)/neg(>24h) class on the equity summary — replace with shared maturity/staleness pill in the hero, since the same state files back the whole page (comment at lines 201-205 says so)
- Replace the ~90 lines of hand-rolled SVG sparkline math (bootEquityChart) with the shared sparkline() component — per-strategy points[].{ts,equity_cents} already fetched
**Preserve / hazards:**
- W.LineChart dependency for the aggregate underwater chart (shared chart widget must be Pulse-skinned or replaced consistently)
- Hand-rolled SVG sparkline path math in bootEquityChart (~90 lines) — replacement with shared sparkline() must preserve per-strategy independent y-axes (the small-multiples design exists BECAUSE an overlay was dominated by one 10x outlier book; see comment lines 210-215)
- Load-bearing semantics comments that must survive migration: concentration_pct is ALREADY a percentage (do not x100, warn threshold is 20 not 0.20 — lines 116-118); data_age_s staleness stamp exists to stop a frozen-writer page masquerading as live (audit H7, lines 201-205)
- Page renders entirely via innerHTML string templates with ${App.escapeHtml(...)} — the innerHTML-escape lint only passes inline escapeHtml; new widgets must use DOM construction per repo lint rule
- No visible polling/WS/teardown in this file, but the SPA shell's global poll may re-invoke App.pages.risk — bootDrawdownTable mixes replaceChildren + appendChild ordering that a naive rewrite could double-render

### risk-lens  ·  273 loc  ·  complexity: low

**Hero answers:** (panel-revised, actionable-first) Does anything need de-levering right now — armed feature-drift or fat-tail exposure? Theta-carry intent attribution demotes to section 1.

**Info-viz:**
- Verdict hero big-number: total_pnl_cents with theta-share breakdown — pnl_attribution.total_pnl_cents, components.{theta,delta,gamma,vega,residual}, n_days already fetched
- Horizontal signed contribution bar (stacked or diverging) replacing/augmenting the attribution DenseTable — components + cumulative fields exist per Greek
- Tail-widening ratio as a big-number with amber threshold styling — copula_stress.tail_widening exists; muted/amber when t_copula_available=false (degraded, not red)
- Drift armed_count/total_count as a maturity-rail-style fraction pill in the section eyebrow — drift_scale.armed_count/total_count/envelope already parsed into the summary string
**Preserve / hazards:**
- 60s setInterval poll with DOM-presence-based self-teardown (checks #rl-attr-mount each tick, clears its own timer) — redesign must preserve or replace this teardown pattern or timers leak across page navigations
- Copula degraded mode is load-bearing semantics: t_copula null / t_copula_available=false means 'R worker down → Gaussian only' and must render muted, NOT red — a naive reskin that colors the t-copula row red reintroduces the fake-fat-tail bug the comments explicitly fixed
- innerHTML escape lint: every ${} must stay wrapped in App.escapeHtml if innerHTML string templates are kept; new widgets should use DOM construction per repo lint rule
- Color-law conflicts in current code: 'armed' uses badge pos (green) but green is reserved for live-confirmed money — needs remap; neg/pos classes on P&L cells encode sign not breach
- Single composite endpoint /api/portal/risk-lens — three sections share one fetch; per-section error states (status: error / no_attribution / data_unavailable) each have distinct empty/error renders that must be preserved

### settings  ·  303 loc  ·  complexity: medium

**Hero answers:** (queue/control variant, panel-revised) Is anything manually halted or overridden right now — and what can I release? Auth state moves to a shell badge, never this hero.

**Hero data (existing):** localStorage['sibyl-api-key'] (presence/length, client-side) + /api/strategies -> strategies[].halted (halted/total count) + /api/audit-trail?overrides_only=true&limit=1 -> events[0].timestamp/reason for last operator action — exactly the three stats the existing settings-strip already computes

**Info-viz:**
- HALTED/TOTAL StatCard -> big-number stat with status pill semantics: 0 halted = grey/neutral (not green — no money confirmed), >0 halted = red pill per color law (an operator-initiated halt is an active breach-state, arguably red is legitimate here vs amber)
- HALTED/ARMED cell in the strategies table -> shared status pill component (currently hand-rolled `pill halted/armed` classes in an innerHTML render fn)
- LAST OPERATOR ACTION StatCard -> big-number relative-time ('3d ago') with reason as sub-line, already computed by fmtAgo() from /api/audit-trail; could add a mute/amber tint when the last action was a HALT vs a CLEAR (evt.override_type exists)
- API KEY StatCard -> status pill ok/fail instead of unicode check/cross glyphs (value '✓ set' / '✗ missing')
**Preserve / hazards:**
- POST action flows: per-row halt/clear buttons hit /api/portal/halt-strategy and /api/portal/clear-killswitch through W.ActionPanel.callApi, then App.navigate('settings') to re-render — incident-time control surface, must not regress
- window.prompt() (halt reason) and W.ActionPanel.confirm() (clear) blocking dialogs inside global handlers
- Global handler sharing: window.__sibylHalt / window.__sibylClearHalt are defined with `|| (...)` — deliberately reused from/by the strategies page; redefining or renaming them breaks cross-page dedup
- Inline onclick= handlers in DenseTable innerHTML cell renderers with App.escapeHtml-interpolated strategy names — the innerHTML-escape lint only passes the inline ${App.escapeHtml(...)} pattern; DOM-construction rewrite must preserve escaping
- Cookie side-effects on page boot: settings visit heals a missing sibyl-api-key cookie (SameSite=Strict + conditional Secure on https) for the Grafana iframe WebSocket auth — presentation-only migration must keep this boot logic byte-equivalent in behavior

### sports  ·  1699 loc  ·  complexity: medium

**Hero answers:** Is there a positive-edge sports opportunity live or imminent right now — and how fresh is the snapshot it's based on?

**Hero data (existing):** GET /api/portal/opportunities/snapshot — count of opportunities with edge_vs_reference_cents (fallback edge_vs_market_cents) > threshold across domains{nhl,mlb,nfl}.opportunities, max deriveStatus(op)=live/imminent, plus snapshot.last_updated vs stale_after_s for the freshness qualifier. All computed client-side today (railQuality/bestEdgeOf/deriveStatus already implement it per-row).

**Info-viz:**
- Verdict hero big-number: count of rows with edge_vs_reference_cents >= +1¢ (bestEdgeOf already computes best available edge per row) + count of deriveStatus=live games — all from the snapshot already fetched
- Snapshot-freshness maturity rail / accruing pill in the hero: computeAge(last_updated) vs stale_after_s — currently a text label ('updated Xm ago' / STALE prefix); a maturity rail with amber-past-cadence maps directly to the color law
- Per-domain status pills: dom.status (regular_season/playoffs/preseason/offseason) + opportunity count already render as ad-hoc badges — replace with shared status pill (offseason=mute, preseason=accruing, active=live/cyan)
- Existing 4px status rail (railQuality: strong/weak pos/neg, live, dead) is a proto-maturity-rail — port to the shared rail component; note current green usage for positive edge violates the new color law (green is RESERVED for live-confirmed money; unconfirmed edge should be cyan/amber)
**Preserve / hazards:**
- POST action flows: 'Refresh All' and per-domain 'Refresh' buttons POST /api/portal/opportunities/refresh via App.fetchJSON (must keep auth headers — a raw fetch 401s, documented in-file); spinner/disabled button state machinery around both
- Auto-refresh side effect on page entry: App.pages.sports fires a background POST refresh when the cache is empty OR stale (_isCacheEmpty/_isCacheStale) — presentation rewrite must preserve this behavior exactly
- 30s countdown ticker (setInterval, _countdownTimer): mutates T- cells in place via DOM datasets (data-start-ms/dur-ms/closes-ms), flips scheduled→LIVE→DONE without refetch, and triggers a full renderAll() on status-group transitions; NO teardown on page navigation — interval leaks unless the SPA router clears it (module-level timer, cleared only on re-entry)
- Client-side derived data semantics that must not change: deriveStatus/statusFromMs time-derivation (per-domain game durations 3.5h NFL / 4h MLB-NHL), isFuturesOp detection, uniform_prior model suppression (fake-0.5 futures model prob em-dashed in Mdl/K↔M/M↔S/EV), EV% gated on same reference availability as EV¢ — several are audit-fix behaviors with in-file citations
- Interactive state preserved across re-renders: _state.sort per-domain (default '_status_group' pseudo-column with LIVE→scheduled→DONE grouping + finished divider), _state.expanded (row detail panels), _state.collapsedSubsecs (Games/Futures collapse with ':expanded' override keys) — full renderDomain rebuild on every sort click/row toggle

### strategies  ·  179 loc  ·  complexity: low

**Hero answers:** (panel-revised) Is every strategy armed, and is the portfolio profitable this week? All-time realized (a survivorship-flattered number) demotes to a secondary stat.

**Hero data (existing):** /api/strategies → strategies[] fields: halted (halted count), realized_90d_cents (all-time realized P&L, summed), n_filled, strategy count — all already computed in renderStrip() today

**Info-viz:**
- Verdict hero big-number: summed realized_90d_cents all-time P&L + halted count — the strip already computes exactly this; collapse 6 StatCards into hero + supporting stats
- Status pill for State column already exists as ad-hoc `.pill halted/armed` spans — migrate to shared status pill (fail=halted red only if a true breach; halted-by-operator arguably amber/mute per color law)
- Maturity/accruing treatment for the 7d/30d windows: page already distinguishes null='not tracked' vs real values (sumOrNullNonZero) — render 'not tracked' as amber/accruing pill instead of muted em-dash + 'not tracked' delta text
- P&L cells (realized_7d/30d/90d_cents) use pos/neg color today — note color law: green is RESERVED for live-confirmed money; these are largely paper-book realized figures, so pos should likely become cyan/neutral, not green
**Preserve / hazards:**
- Action buttons in the table: halt (POST /api/portal/halt-strategy with window.prompt for reason) and resume (POST /api/portal/clear-killswitch with ActionPanel.confirm) — real mutation flows, must survive reskin exactly
- Global window.__sibylHalt / window.__sibylClearHalt functions wired via inline onclick attributes in innerHTML-rendered cells — fragile string-templated handlers; DOM-builder migration must re-bind these
- App.navigate('strategies') after each action forces a full page re-render — redesign must preserve this refresh semantic
- Page renders via innerHTML string templates in DenseTable column render callbacks (incl. escapeHtml-inline pattern the innerHTML lint requires); new widgets should use DOM construction per the innerhtml lint rule
- Subtle data-honesty logic in renderStrip (sumOrNullNonZero all-zero-window ⇒ '—' not '+$0.00'; '90d' key is really all-time realized-only) — comments carry audit history; must be preserved verbatim in the new hero

### synthesis  ·  247 loc  ·  complexity: low

**Hero answers:** (feed variant, panel-revised) What is the latest synthesis lesson, when did it land, and does it require operator action? Hero = freshness + latest headline; lesson prose dominates below.

**Hero data (existing):** /api/portal/lessons?days=30&kind=synthesis&limit=20 — lessons[0].created_at (freshness vs daily 10:30 EDT / weekly Sun cadence), lessons[0].summary + source; supporting volume from /api/portal/lessons?days=14&limit=1000 total count

**Info-viz:**
- Verdict hero big-number + freshness pill: age of newest kind=synthesis lesson (created_at already fetched); amber if older than the daily 10:30 EDT cadence + STALE_GRACE-style band, grey/mute if never — maturity/cadence drives the color, not red
- 14d activity sparkline: lessons?days=14&limit=1000 rows carry created_at — bucket per-day counts into a sparkline() in the hero or above the kind/source tables, replacing the reader's need to infer volume from two count tables
- Kind/source count tables → horizontal bar-in-row (count column rendered as proportional bar + number), since both are pure count rankings already computed client-side
- Cluster occurrence count (×N on each synthesis card) → accruing pill instead of text suffix; per-card source badge → status pill (mute)
**Preserve / hazards:**
- Rendering is 100% innerHTML string templates with inline ${App.escapeHtml(...)} — the repo's check_innerhtml_escapes.py lint only recognizes that inline pattern, so a rewrite to el()/svgEl() DOM construction is actually the sanctioned direction, but any interim innerHTML refactor must keep the exact inline-escape idiom or the lint goes red
- Theme-clustering logic in bootSynthesis (_themeKey folds source into the key; most-recent row wins as representative; ×N count) is data-semantics the operator relies on — must be preserved verbatim, not 'simplified' during reskin
- _stringify field-priority fallback (headline→summary→title→name→description→detail→pattern→JSON slice) guards against the '[object Object]' regression from the 2026-05-03 visual audit — two synthesizers emit different shapes; keep it
- <details>/<summary> expand-collapse with first card open is the page's only interactivity; a card-widget redesign must keep an equivalent disclosure affordance
- bootByKind and bootBySource independently fetch the identical /api/portal/lessons?days=14&limit=1000 payload — tempting to dedupe into one fetch; that is safe (same endpoint) but is a behavior change to test, not a pure reskin

### tomorrow  ·  703 loc  ·  complexity: medium

**Hero answers:** Can I trade tomorrow morning — is anything halted, and how many candidates are teed up?

**Hero data (existing):** /api/portal/tomorrow — halts.count (0 = unblocked, else red breach), summed opportunities.domains[*].opportunities.length, festina.staleness.age_days/is_stale, promotion_queue candidates with decision==="PROMOTE". All already fetched in the single composer payload.

**Info-viz:**
- Halts counter → big-number stat with red-only-on-breach: data.halts.count already drives a .bad class toggle; make it the verdict hero's primary signal (0 halts = 'tomorrow is unblocked' in the empty-state copy already)
- v1.0 release clock C4/C5 → maturity rails: c4.days/target_days (7) and c5.days/target_days (30) are literal soak-progress fractions — currently rendered as 'X / Y d' text in StatCards. Also fixes a color-law violation: 'soaking' is amber (accruing), READY should not be green unless the gate genuinely passed
- Festina staleness → status pill + age: staleness.age_days + is_stale boolean already fetched; replace the innerHTML kv-grid STALE/fresh badge with pill(ok/warn) driven by is_stale
- Promotion queue collapse summary → pill row: promoteCount / rows.length already computed; render as accruing-amber pill ('12 WAIT · 0 promote-ready') instead of text — WAIT is immature, not bad, per maturity-drives-color
**Preserve / hazards:**
- 30s setInterval poll (state.pollTimer) with self-teardown keyed on document.getElementById('tomorrow-domains-mount') presence — redesign MUST keep an element with that id or renamed teardown logic, else the poll leaks across page navigations
- Three-fetch structure with independent soft-fail: /tomorrow composer + separate /calendar/24h and /v1_release_clock fetches each degrade to their own error stripe; per-section error/empty/loading states (App.renderError/renderEmpty/renderLoading) must survive the reskin
- Interactive expand/collapse toggle in promotion queue: addEventListener wired from the nonce'd page script because CSP (script-src 'self' 'nonce-…', no unsafe-inline) blocks inline onclick — any new interactive elements must follow the same pattern
- innerHTML lint constraint: check_innerhtml_escapes.py only accepts inline ${App.escapeHtml(...)}; new widgets are supposed to use DOM construction — the Festina kv-grid and promotion summary are innerHTML templates that should be migrated to el() builders
- Color-law conflicts to resolve, not just reskin: badge good (green) currently used for 'fresh' staleness, PROMOTE verdicts, healthy domains, and READY clocks — none are live-confirmed money; c4Class/c5Class 'good' and severityClass 'green' need remapping to cyan/amber

