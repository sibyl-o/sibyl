# Dashboard visual audit — what else needs work (2026-06-21)

Source: live gmk Playwright capture (21 pages: screenshots + text + console/network) → 8-agent adversarial workflow (75 findings, 37 verified: 30 confirmed/7 partial/0 refuted).

Both key claims verified: `python -m sibyl` will fail (no `__main__.py`, only a console-script entry point), confirming the FEST-1 root cause. Now finalizing the report.

## TL;DR

- **Biggest lever — kill the per-page boot fan-out.** Every page fires 23–39 cold XHR per navigation (live=39/4.3s, chatops=36, positions=30, festina=29; even prs fires 23 for a 1-PR/899-char page). The overhaul fixed the topbar poll→WS but left page boots untouched, and there's provable over-fetch (live hits `/api/trading` 2×, chatops hits `/actions` 5× and `/lessons` 2× on one mount). No composite endpoint exists. This dominates first-paint on a Cloudflare tunnel.
- **One page reads as fully broken: paper-trading.** All 8 panels + the stat strip are empty headers for ~3.5s because the page does a blocking 8-endpoint `Promise.all` with zero progressive render and no skeletons.
- **Three flagship-explaining panels are dark, not maturing.** Festina's "configured priors vs empirical IC" renders every prior weight `—` (root cause: `python -m sibyl` exits non-zero — there is no `src/sibyl/__main__.py`); Festina composite-IC trend is 8 rows of dashes; risk-lens' top strip + largest widget are empty (`pnl_attribution.json` never written in paper).
- **Honesty bugs that mislead the operator.** paper-soak's explainer flatly contradicts its own table ("7/8 NOT_IN_SOAK" vs 7 in soak); futures subtitle hardcodes "ES/MES/NQ/MNQ" (live roots are ES MES ZN ZB VX); sports advertises 3-way "sportsbook consensus" but 2/3 columns are em-dash on all 66 rows (ODDS_API_KEY unset) with no banner.
- **Decision-surface defects.** tomorrow's MLB headline is a guaranteed-no-edge World Series futures (KXMLB-26-TOR) hiding 65 real game edges; models registry buries 6/7 production models (incl. equities_v7) on pages 2–6 with no status sort; prs MERGEABLE hero is permanently stuck "computing…" (deadlocks the Merge button).
- **False-alarm machines on the alpha-watch pages.** alpha-health scores the deliberately-frozen equities_v7 yellow "model_old" (will trip red at ~88d purely by clock) and headlines a structurally-always-0% funnel conversion.
- **Two cheap global wins.** ORJSONResponse deprecation warning fires per-request (structural log flood — verified via TestClient); empty/error/loading helpers are wired on only 3/21 pages.
- **Visual-density debt.** futures, markets, prs leave large dead vertical/horizontal space; the settings kill-switch control table (incident-time surface) has an ~850px dead gap between strategy name and the HALT action.

## Systemic / cross-cutting

| id | sev | problem | evidence | fix | effort |
|---|---|---|---|---|---|
| XC-PERF-01 | **P1** | Per-page boot fans out to 23–39 separate XHR; no composite/bootstrap endpoint. | xhr_calls: live=39/4284ms, chatops=36, positions=30, festina=29, prs=23 for 899 chars/1 PR (load-time tracks round-trips not data). live.html fires 10 `bootXxx()`; no `/api/portal/(page\|overview\|bootstrap)` exists. `DashboardDataReader` is in-process. | Add per-page composite endpoints (mirror the working `/api/portal/tomorrow` fan-in) returning one snapshot; keep WS for deltas. Start with live, chatops, festina. | L |
| XC-PERF-02 | P2 | Same endpoint hit 2–3× per load at different limits; `App.fetchJSON` has no coalescing. | chatops `/actions?status=recent` 3× (181/297/345), `pending` 2× (180/261), `intake/{voice,photo}` 2×, `lessons` 2× (535/586); live `/api/trading` 157+328. | Short-lived (2–5s) URL-keyed coalescing cache in `App.fetchJSON` (zero per-page edits) → removes ~6 of chatops' 36; later, fetch-at-max-limit-then-slice. NOTE: topbar does **not** yet stash nav/trading in shared `App.state`. | S→M |
| XC-LOG-01 | P2 | `ORJSONResponse` deprecation warning floods prod logs once per JSON response. | `ops_dashboard.py:2531` sets it as `default_response_class`; fastapi 0.137.2 decorates it `@deprecated`; verified via TestClient: 1 request → 1 warning. portal_routes has 0 `response_model` (all raw dicts). | Replace with a ~10-line in-repo `JSONResponse` subclass overriding `render()` with `orjson.dumps(option=OPT_NON_STR_KEYS\|OPT_SERIALIZE_NUMPY)` — keeps the speedup + NaN→null fix, sheds the decorator. Prefer over `filterwarnings`. | S |
| XC-CONS-01 | P2 | Empty/error/loading helpers wired on only 3/21 pages; ~18 hand-roll muted placeholders. | `App.renderEmpty/Error/Loading` at `portal.js:1296/1316/1334`; called only by recommendations/tomorrow/live. 17 pages hand-roll error placeholders in catch blocks. | Migrate the ~4–6 **panel-level** placeholders per page to the helpers (leave legitimate muted captions/em-dash cells alone). Prioritize risk, positions, festina, chatops. | M |
| XC-DENS-01 | P2 | paper-trading panel bodies + stat strip empty at capture (slow blocking boot). | `paper-trading.txt` visible_chars=1173, literal `…` summary; load=3453ms. (Proximate to paper-trading-1.) | Render static strip + per-panel skeletons synchronously on init; defer structural fix to XC-PERF-01. | S |
| XC-POLISH-01 | P3 | Topbar CI cell shows `—` on fast pages vs `✗` elsewhere (first-paint race). | live.txt/prs.txt `CI —`; 7 other pages `CI ✗`. `_refreshCiHealth` only on 30s timer (portal.js:658), seeded `—`. | Kick `_refreshCiHealth()` eagerly on shell init; distinct loading-dot vs `—` unknown state. | S |

## Per-page findings

### Live
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| live-greeks-dead | P2 | Portfolio Greeks panel: green **FRESH** badge over all-0.00 grid with "0 option · 0 equity". (Corrected: IPC *is* fresh — zeros = genuinely flat book, not a write failure; defect is UX ambiguity.) | Empty-state when `n_options+n_equity==0`; derive badge off JSON mtime. | S |
| live-volregime-missing | P2 | "Vol regime: missing"; `contract_edges.json` 9d stale; headlines "TOP 5 OF 61" shadow/0-OI edges as live. Backend computes `age_s` but frontend never reads it. | Surface 9d age in panel header (red); collapse the ranked list to "edge data stale 9d" when >24h. | M |
| live-boot-fanout-39xhr | P2 | 39 XHR / 4.3s — highest of all 21 pages; several endpoints overlap what `/api/portal/tomorrow` already aggregates. | Add `/api/portal/live` composer (≈13 endpoints → ~3 fetches). | L |
| live-greeks-fresh-badge-mismatch | P3 | Greeks says FRESH while adjacent DX feeds panel says 2 STALE / 3-of-5 active. | Derive both badges from the same freshness check. | S |
| live-crypto-8986-trades / live-day-pnl-negative | P3 | Crypto book 8986 trades (65× next book) + HALT with no rate context; Day P&L −$631 has no % vs $908k NAV / no driver. | trades/hr annotation + warn tint when ≫median; add `−0.07%` subtitle + per-book attribution. | M |

### Tomorrow / Recommendations
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| tomorrow-mlb-top-contract-noedge | P2 | MLB headline = no-edge WS futures (KXMLB-26-TOR, Edge `—`); futures are *structurally* prepended to index 0 by `dedupe_event_opportunities`, hiding 65 game edges. | `renderDomains` picks top by max `\|edge\|`, skipping None-edge opps. | S |
| tomorrow-promotion-all-wait | P3 | 6 promotion candidates all WAIT — a span-6 wall with 1 bit of info. | Collapse same-verdict behind a one-line summary. | S |
| rec-conviction-bars-indistinguishable | P3 | Conviction bars (the primary sort axis) all 20–47% filled — visually unrankable. | Normalize bar fill to visible min..max. | S |
| rec-stale-run-not-flagged | P3 | 53.3h-old run drives "12 orders to place" with no amber staleness cue. | Show run date + amber tint past ~24h. | S |
| tomorrow-latency-flush-debug | P3 | `latency flush failed: Failed to fetch` debug noise on every navigation; the client latency telemetry never lands. | `navigator.sendBeacon()` / `keepalive:true`; suppress AbortError. | S |

### Trade (positions / strategies / paper-trading)
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| paper-trading-1 | **P1** | All 8 panels + stat strip render empty headers for ~3.5s — blocking `Promise.all`, no progressive render/skeletons. | Render strip + skeletons synchronously; settle panels independently. | M |
| strategies-1 | P2 | PnL 7d / 30d / Sharpe 30d structurally `—` for 16/17 rows (`ops_dashboard.py:2988-2993` hard-nulls). | Compute rolling windows from joined `pnl_history`, or drop the columns. | M |
| strategies-2 | P2 | "PnL 90d" column = all-time realized (`:2990` sets `realized_90d_cents = realized`), same number as the "all-time" hero. | Rename column header to "PnL all-time". | S |
| positions-1 | P2 | Alpaca live 16d stale on reconcile (389.7h) vs Public 8m. (Corrected: per-row cells *do* render red; gap is the account-header has no aggregate freshness + DRIFT hero is staleness-blind. Bonus bug: strip `asof` never turns red because `.muted` is declared after `.neg` in portal.css.) | Per-account freshness badge; DRIFT hero degrades to "stale" past threshold; fix the muted/neg class-stacking. | M |
| strategies-3/4 | P3 | FILLS column conflates rebalance cycles (8986) with true fills; 6 equities-horizon rows show identical +$320.54 (shared ledger). | Split/rename "Activity" vs "Fills"; collapse horizons or note shared-ledger total. | S/M |
| positions-2/3 | P3 | Stale subtitle "value/MTM: pending mark_cents" (29/32 now marked); VRP `—` rows lack a "marks pending" tag. | Drop/make-dynamic the subtitle; add per-account "marks pending" tag. | S |

### Risk / Festina / Futures
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| FEST-1 | **P1** | "Configured priors vs empirical IC" renders every prior weight `—`. (Corrected root cause — **verified**: not a parser/name-mismatch; `portal_routes.py:921` runs `python -m sibyl …` but there is **no `src/sibyl/__main__.py`**, only `[project.scripts] sibyl=sibyl.cli:app`, so it exits non-zero → `configured_weights` empty.) | Invoke the `sibyl` console-script (or add `__main__.py`); add degraded-state hint when `configured_weights.length===0`. | M |
| FUT-1 | P2 | Subtitle hardcodes "ES / MES / NQ / MNQ"; live roots are ES MES ZN ZB VX (NQ/MNQ not enabled; VX holds the only open position). | Drive subtitle from `allocation.enabled_roots`. | S |
| FEST-2 | P2 | Composite-IC trend: 8 rows all `rank_ic=—`/N=0 — reads broken, not maturing; this is the panel for ADR-002's kill-trigger. | Replace dash-table with one maturation line; surface N=0 as a job-health signal. | S |
| FUT-2 | P3 | Page sparse — all content in top ~45% of viewport (1506 chars). | Fill lower half with TSMOM bar chart / futures P&L sparkline / efficacy-gate status. | M |
| RISK-1/2 | P3 | Same 16-strategy list rendered 3× (curves + dd bars + table); domain exposure 99% equities but 4 sub-1% domains each get a full 0% row. | Fold table into sortable tiles; collapse sub-1% domains into "other". | M/S |
| FEST-3 | P3 | TOP HOLD / TOP EXIT "Accel" column = +0.000 every row — dead column. | Drop Accel where it's structurally 0, or trace the join. | S |
| ALL-1 | P3 | `latency flush failed` debug on every page — portal-wide latency telemetry silently dead. | `sendBeacon`; verify endpoint mounted. | S |
| ALL-2 | P3 | Festina serializes 3 awaits adding ~1.2s to its 3.66s load. | `Promise.allSettled` the independent festina fetches. | M |

### Monitor (models / audit / markets)
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| models-sort-default | **P1** | Page 1/6 is 50 crypto experimental rows; 6/7 production models (incl. equities_v7) buried on pages 2–6 (alpha-by-domain order, no status sort). | Pre-sort by status priority then `trained_at desc`, or default chip to `production`. | S |
| models-metric-cols-unsortable | P2 | Primary/Stability/Quality columns key on synthetic field names absent from rows → click is a silent no-op (3 of 9 columns). | Add `sortKey(row)` per column mirroring the `isRanker()` branch. | S |
| audit-strip-blank-loading | P2 | 6 compliance tiles blank "loading…" while the 500-row firehose is rendered. (Corrected: audit is 7th-slowest at 3519ms not 1st; per-archive counts already memoized — gap is the **missing route-level TTL** on `/api/audit-trail/summary`.) | Add ~30–60s route TTL; instant client-side tile approximation; per-tile skeletons. | S |
| audit-blocked-not-distinct | P2 | Blocked RISK_CHECK rows render byte-identical blue to passing ones (real correlation-cap blocks in the weather book happening now). | Color RISK_CHECK rows by outcome (blocked→warn/neg) or add a pass/block glyph. | S |
| markets-grid-dead-space | P2 | ~500px dead black under the IPC panel; fixed `span-6/span-6` with no dense flow. (Corrected: markets is 4th-sparsest at 1694 chars, not 1st — prs/paper-trading/futures sparser.) | span-4/span-8 or stacked right rail. | S |
| markets-contract-edges-red | P2 | `contract_edges.json` permanently red "9d" — a `required` file that's off-by-design in ADR-002 live → trains alarm fatigue. | Reclassify `conditional` + `missing_reason`; surface reason in tile. | S |
| models-freshest-deprecated / type-dashes | P3 | FRESHEST RETRAIN tile headlines a just-deprecated model; TYPE `—` for whole crypto fleet. | Exclude deprecated from freshest scan; derive classifier label / backfill `model_type`. | S/M |
| markets-ingestion-timer / per-boot-xhr | P3 | Lone red "INACTIVE / Next trigger: —" with no context; 4 markets fetches awaited serially. | Show last/next-run, relabel "Equities ingest timer"; batch the 4 fetches. | S/M |

### Ops / sports
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| sports-sbk-dark | **P1** | SBK column + 2/3 edge pips em-dash on all 66 rows (ODDS_API_KEY unset); page advertises 3-way "sportsbook consensus" with no banner. | Detect all-rows-missing-reference → page-level banner; or configure key / drop the columns + subtitle. | M |
| paper-soak-1 | **P1** | Header explainer claims "7/8 NOT_IN_SOAK" while the table shows 7 in soak, 1 out (`paper_soak.py:173-175` admits production OR shadow_production). | Generate the explainer/count dynamically from the table payload. | S |
| sports-row-flood | P2 | 22 zero-edge WS futures rows interleaved among 44 game rows (scattered via "scheduled" status group). (Corrected: header "66" is correct — don't change it.) | Collapsible Games/Futures sub-sections; default-collapse futures. | M |
| chatops-xhr-dupe-fanout | P2 | 36 XHR; `/actions` fetched 5×, `/lessons` 2× on one mount, re-fired every 30s. | Fetch each stream once at max limit, slice client-side (≈−6 XHR). | M |
| chatops-auto-rate-mislabel | P2 | "AUTO-RESOLVED 0/500 of 24h" — `500` is the fetch limit; HALTS card uses real 24h filter, AUTO-RESOLVED doesn't. | Apply `_within24h`, or relabel "/last 500 resolved". | S |
| chatops-all-expired | P2 | Verdicts panel 50/50 "expired". (Corrected: ALERTs are action-optional by design and *should* expire; real gap = informational ALERT noise co-mingled with actionable GATE/HALT — e.g. GATE 1077/1078 expired unactioned.) | Split informational ALERT feed from actionable verdicts; "N actionable expired" counter. | M |
| architect-daemon-dead-title | P2 | Subtitle ships a permanent "the architect daemon never produced data"; route=`architect`, title/nav=`Synthesis` (incoherent). | Rename route to `synthesis`, drop the apologetic subtitle. | S |
| architect-synthesis-dupes | P2 | ~15 of 20 synthesis cards are 2 restated themes, no dedup. (Corrected: ~8 flywheel + ~7 crypto, not "~20 flywheel".) | Cluster by headline/`detail.patterns`, one card per theme + occurrence count. | M |
| paper-soak-2 | P2 | Telemetry inversion: production equities 0/100 vs experimental crypto 653/100 (equities ranker writes no per-event settlements). (Corrected: equities tied at 0 with nfl/weather, not uniquely worst.) | Extend the adjacent "no ledger data" muted pattern to the events column. | M |
| risk-lens-1/2 | P2 | Top strip = 4 empty hero cards + span-7 P&L-attribution widget dead (`pnl_attribution.json` not written in paper); equities_v7 shows benign grey "no reference" though its drift de-lever is inert. (Corrected: copula panel is top-right above the fold, not below.) | Collapse dead cards to one banner / promote drift table; amber "unprotected" badge for unarmed production models. | M/S |
| alpha-health-1/2 | P2 | Headline "Funnel conversion 0.0%" structurally ~0% over 7d (renders neutral grey, not red); frozen equities_v7 scored yellow "model_old", trips red ~88d by clock. | Headline a 7d-meaningful figure; exempt frozen/canonical models from the age component. | S/M |
| sports-na-edge / empty-state-order | P3 | 2 dead "na" pips per row (~88px); offseason NHL/NFL frames render before live MLB. | Collapse edge cell to live pip when reference globally absent; sort active domains first. | S |
| chatops-scraper-never-run / architect-cadence-empty / by-source-thin | P3 | Single never-run scraper, permanently-empty Cadence recommender, lessons-by-source dominated by auto-noise (pipeline_audit 373). | Fix/collapse dead panels; add "distinct summaries" weighting. | S/M |

### Ops / CI
| id | sev | finding | fix | effort |
|---|---|---|---|---|
| prs-mergeable-stuck | P2 | MERGEABLE hero permanently "computing…"; `mergeStateStatus` stays UNKNOWN (never forced) → Merge button (`merge_state==="clean"`) can never enable. | Use gh's cheaper `mergeable` boolean (already captured backend) for the gate, or poll-until-resolved. | M |
| settings-killswitch-dead-gap | P2 | ~850px dead gap between strategy name and HALTED/action on the incident-time control table (auto table-layout, 3 narrow cols). | Cap table max-width or add `open_positions`/`source` columns (already in `/api/strategies`). | S |
| settings-rbac-static / payload-underused | P3 | "Configured?" hardcodes "server-side only" ×3; rich strategies payload collapsed to name+halt. | Endpoint reporting `SIBYL_DASHBOARD_*_KEY` set booleans; render domain/positions/source. | S |
| cicd-failed-row-refetch | P3 | ~9 per-row drill fetches re-fire every 30s (dedup check is inside `.then`). | Move dedup before `fetchJSON`; only re-annotate changed rows. | S |
| cicd-logtail / fails-subtitle | P3 | Largest panel = raw .NET BrokerServer socket-cancellation noise; FAILS tile "17 / 17 real" redundant. | Filter tail to job/step failures (or collapse `<details>`); drop redundant "real" echo. | S |
| prs-empty-viewport | P3 | Single-PR view leaves ~75% empty; no "main is RED" callout despite cicd showing red main. | Shrink table; add "recently merged" or cross-page "main CI status" companion. | M |

**Genuinely fine (credit):** the global shell (glance-bar, grouped sidebar, ⌘K), the cicd page (repeat-offender panel + sparklines correctly surface the real RED-main emergency), positions (rich per-account MTM), the audit events table itself, the markets freshness sort, and the festina conviction-gate histogram + futures roll calendar are all well-built and need no work beyond the items above.

## Quick wins (S-effort, high value)

- [ ] **FEST-1 fix** — swap `python -m sibyl` → `sibyl` console-script (or add `src/sibyl/__main__.py`); revives the entire priors-vs-IC panel. *(root cause verified)*
- [ ] **XC-LOG-01** — in-repo non-deprecated `JSONResponse` subclass; kills the per-request log flood.
- [ ] **models-sort-default** — status-priority sort (or default chip `production`); surfaces the production fleet.
- [ ] **paper-soak-1** — generate the explainer count from the table payload; stop teaching a falsehood.
- [ ] **FUT-1** — drive futures subtitle from `enabled_roots`.
- [ ] **audit-blocked-not-distinct** + **audit-strip-blank-loading** (TTL) — color blocked RISK_CHECK rows; cache the summary + skeleton tiles.
- [ ] **markets-contract-edges-red** — reclassify `conditional` + `missing_reason`.
- [ ] **tomorrow-mlb-top-contract-noedge** — skip None-edge opps in `renderDomains`.
- [ ] **XC-POLISH-01** — eager `_refreshCiHealth()` on shell init.
- [ ] **positions-1 (CSS half)** — fix the `.muted`-after-`.neg` source-order so the `asof` strip can turn red.
- [ ] **XC-PERF-02 (cache half)** — URL-keyed coalescing cache in `App.fetchJSON` (zero per-page edits, drops chatops/live dup fetches).

## Recommended sequence

**Wave 1 — honesty + dead panels (mostly S, highest trust impact).** FEST-1, paper-soak-1, FUT-1, models-sort-default, sports-sbk-dark banner, audit-blocked-distinct, markets-contract-edges-red, tomorrow-mlb-headline, prs-mergeable (switch to `mergeable` bool). These are the operator-misleading defects; almost all are S/M and independent.

**Wave 2 — global hygiene (S/M, broad).** XC-LOG-01 (orjson), XC-PERF-02 coalescing cache, XC-POLISH-01 CI-cell, positions-1 (account freshness + CSS), audit-strip TTL, paper-trading-1 (skeletons). Ships perceived-perf + consistency without the big refactor.

**Wave 3 — the perf refactor + density (L/M).** XC-PERF-01 per-page composite endpoints (start live → chatops → festina), XC-CONS-01 helper migration on high-traffic monitor pages, and the density rebalances (futures, markets, settings kill-switch table, risk-lens strip collapse). Wave 1+2 de-risk and inform the composite-endpoint shapes before the L investment.

**Wave 4 — polish backlog (P3).** Remaining dedup/labeling/empty-panel items (architect rename + dupes, chatops feed split, alpha-health frozen-model exemption, strategies column relabels, cicd log-tail filter).
