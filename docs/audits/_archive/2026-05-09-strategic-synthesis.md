# Sibyl Strategic Synthesis — 2026-05-09

**Audience:** operator (CTO/founder)
**Scope:** routines, position visibility, futures domain, P&L truth, tech-debt triage, ADR posture
**Inputs:** ADR-001..004, dashboard audit 2026-05-02, last 100 commits, paper-state ground truth, 17 active routines, PositionsLedger + TradesAttribution + LessonConditioner shipped Phase 1–3

---

## 0. Acknowledging the Last Two Weeks

Massive ground gained since 2026-04-23 that this plan builds on, not over:

- **PositionsLedger** end-to-end (migration → Python API → 3 reconcilers → drift policy → 10-min cron → `/api/portal/positions/ledger`)
- **TradesAttribution** end-to-end (`trades` table, regime tagger, `TradeRecorder`, per-lesson/regime/strategy queries)
- **Lesson conditioning loop** (relevant_to top-K, sticky A/B, ConditioningEval, auto-deprecate cron)
- **IBKR options chain enumeration + Greeks** (last commit before this conversation)
- **IB Gateway bare-metal on gmk** with Xvfb autostart + `IbkrConnectivityMonitor` + dashboard widget
- **Sports tab on dashboard** (Kalshi × model × sportsbook EV)
- **5 new fetchers** (Finnhub forward earnings, SEC 8-K + 13D, FMP forward calendars, 3 UW, SOL/AVAX intraday)
- **Settler infrastructure** (KXFEDDECISION, KXCPI/KXPAYROLLS, NHL → PgEventBus)
- **ADR-004** (multi-domain fan-out — lifts ADR-002's equities-only restriction)
- **17 routines already deployed** (5 LLM-burning daily on average, peaks 6/day on Tuesday)

**What this means for the plan:** the four asks all become *narrower than they look*. Most of the plumbing exists. The work is verification, last-mile wiring, and discipline — not greenfield.

---

## 1. The Money Question (highest priority)

### Ground truth from paper state files (verified 2026-05-09)

| Trader              | Open positions | Realized | Unrealized | History points |
|---------------------|----------------|----------|------------|----------------|
| economics           | **275**        | $0       | **−$875.50** | 730            |
| harvester (NFL/MLB) | 104            | $0       | −$26.60    | 34             |
| vrp                 | 0              | **+$5.82** | −$0.06   | 50             |
| mlb                 | 0              | $0       | $0         | 1              |
| nhl                 | 0              | $0       | $0         | 2,692 (no trades) |
| mm_economics        | 2              | $0       | $0         | 2              |
| weather_fx          | 0              | $0       | $0         | 1              |

**No `paper_equities_state.json` exists** — equities reads/writes through Festina shadow + `paper_trading_state` (PG) instead.

### What this actually says

**(a) The economics trader is a zombie.** 275 open positions, 0 closed, $0 realized over 730 history points. It opens, never settles. Either the settler isn't matching, or the contracts haven't expired. Cash dropped from $10,000 to $9,934 unrealized — silent bleed nobody is reading because it doesn't show as realized loss.

**(b) NHL has 2,692 history points but 0 trades.** The pipeline is *running* but never *triggers* — meaning either zero edge surfaces, zero signals pass risk gates, or settlement is broken upstream. Worth knowing which.

**(c) VRP is the only realized-positive strategy.** $5.82 over 50 ticks. Trivial scale, but the only bright spot. ADR-003's call to wire VRP into VX/VXM futures (Phase 3) is the single highest-EV piece of work in the futures plan.

**(d) Most "active" paper traders are dormant.** mlb/nhl/mm_economics/weather_fx all sit at $0/$0. The dashboard would show "active" because the service is up, but no trades are flowing.

### Why this happened (architectural, not behavioral)

The dashboard surfaces *position counts*, not *trade flow* or *settlement health*. A trader can show 275 open positions and look healthy while quietly bleeding for weeks because:

1. **No daily P&L attribution routine exists** — TradesAttribution is built, never queried on schedule
2. **Settlement→WS pipeline doesn't exist** (dashboard audit 2026-05-02 critical #C3 — still open)
3. **"Open position count" isn't a useful health metric** — closed-trade win rate is

### Concrete actions

| # | Action | Owner | Estimate |
|---|--------|-------|----------|
| M1 | New routine: **`18-pnl-truth-daily`** queries TradesAttribution per-domain + per-strategy + writes `routine_outcome` lesson with anomalies | claude routine, weekday 22:00 UTC | 1 day |
| M2 | New routine: **`19-zombie-trader-sweep`** flags any trader with 0 realized over 7d but >0 open positions; writes lesson + Telegram alert | claude routine, daily 12:00 UTC | 0.5 day |
| M3 | Investigate economics 275-zombie root cause (settler not matching, or contracts not expiring) — burn one focused session | operator + agent | 0.5 day |
| M4 | Wire settlement → LiveEventBus → /ws/live (dashboard audit C3) | code subagent | 1–2 days |
| M5 | **Re-validate Equities v7 IC=0.139** post-bugfix — prior audits flagged 5 look-ahead instances + collapsed predictions; verify the IC was reproduced after fixes | code subagent + operator approval | 2 days |

**M5 is load-bearing for ADR-002 §2.** The entire Festina pivot rests on v7 alpha being real. If the IC was generated with leaked features, Festina is allocating against noise. This is the single most important verification before adding more capital, regardless of how good the discipline layer looks.

---

## 2. The Routine Allocation (10 daily, weekday-aware)

### Current state (17 routines, mixed cost)

LLM-burning routines per day (excluding zero-cost shell-only and per-minute consumers):

| Day | Routines | Burning |
|-----|----------|---------|
| Mon | morning-health · memory-sync · research-audit | 3 |
| **Tue** | morning-health · memory-sync · pre-festina · post-execute-review · research-audit · research-hypothesis | **6** |
| Wed | morning-health · memory-sync · research-audit | 3 |
| Thu | morning-health · memory-sync · research-audit · research-hypothesis | 4 |
| Fri | morning-health · memory-sync · research-audit | 3 |
| Sat | morning-health · memory-sync · weekly-meta-review · research-tournament (narrative-optional) | 3–4 |
| Sun | memory-sync · weekly-lessons-synthesis | 2 |

**Average ~3.4 LLM-burning routines/day, peak 6 on Tuesday.** Well under the 10/day budget.

### Gaps the user asked about

| Gap | Coverage | Evidence |
|-----|----------|----------|
| Flywheel (anomaly→ticket→tournament→deploy) | **Yes** — anomaly_to_ticket subscriber + recurring-anomaly-detector + weekly synthesizer + auto-deprecate | live since 2026-04-26 |
| Lessons | **Yes** — daily memory-sync (16) + weekly synthesis (13) + auto-deprecate (17) + conditioning eval | live since 2026-04-29 |
| Tournaments | **Partial** — Saturday tournament run (09); no daily decay watcher | gap |
| Failures / trips | **Partial** — daily kill-switch reset cron + DrawdownMonitor.reset(); no Claude-driven "what tripped today and why" routine | gap |
| Position drift | **Yes** — 10-min positions reconciler writes drift outcomes | live since Phase 1.6a |
| Per-domain settlement health | **No** — no routine reads sibyl_events grouped by domain to flag a stalled stream | gap (this is M3's source data) |

### Proposed allocation (12 LLM-burning daily, peak 7 on Tuesday)

**Add 5 new routines, kill 1, demote 1:**

| # | Routine | Cadence | Cost | Purpose |
|---|---------|---------|------|---------|
| **18** | `pnl-truth-daily` | Mon–Fri 22:00 UTC + Sat–Sun 12:00 UTC | claude | Per-domain TradesAttribution rollup; flag any domain with realized<−$50 in 24h |
| **19** | `zombie-trader-sweep` | Daily 12:30 UTC | claude | Detect strategies with open>0, realized=0 over 7d |
| **20** | `tripwire-postmortem` | Daily 14:00 UTC, ONLY if a kill-switch tripped or drawdown alert fired | claude (conditional) | Reconstruct what tripped, write a `routine_outcome` lesson |
| **21** | `settlement-stream-health` | Daily 11:00 UTC | claude | Check sibyl_events grouped by domain over 24h; alert if any domain stalls |
| **22** | `equities-skip-saturday` | — | — | Refactor: 01-morning-health drops Saturday for equities-specific checks; betting-domain checks continue 7d |

**Kill / demote:**
- **Demote 14-daily-lessons-synthesis** if it overlaps with 16-daily-memory-sync — verify, then merge
- **Verify 15-pipeline-audit** still has a cron entry (file exists, not in crontab.txt) — wire or archive

**Day-of-week posture:**
- Equities-only routines (pre-festina, post-execute-review): already weekday-only ✓
- Betting-market routines (settlement-stream-health, zombie sweep): 7-day ✓
- Morning-health: split into `morning-health-equities` (1–5) + `morning-health-betting` (1–7)

**New per-day max:** ~7 on Tuesday, ~5 average. Well under 10/day.

### Implementation order

1. M1 + M2 (routines 18–19) — highest leverage, both build on TradesAttribution which already exists
2. Routine 21 (settlement health) — reuses ADR-004 verification SQL
3. Routine 20 (tripwire) — needs a new `kill_switch_history` rollup; may slip
4. Refactor 01 / verify 14, 15 — last (housekeeping)

---

## 3. Alpaca Position Visibility

### Current state

- **AlpacaReconciler exists** (`src/sibyl/positions/reconcilers/alpaca.py`) and writes to positions_ledger
- **AlpacaClient.get_positions()** hardcodes `domain="equities"` (line 534); doesn't parse `asset_class` from Alpaca's response
- **AlpacaReconciler.reconcile()** hardcodes `domain="equities"` in the upsert (alpaca.py:94) — so even if the client returned options, the ledger row would be tagged equities
- **OCaml DX** has `parse_position_instrument()` that detects `asset_class == "us_option"` and parses OCC symbols, but writes to `/tmp/sibyl-dx/positions.json` IPC where `PositionEntry` has **no `asset_class` field** — Python can't distinguish on the receiving side
- **Equities staleness** — daily reconciler runs once at 17:00 UTC; the new 10-min positions reconciler is the actual fix, the staleness complaint is now fixed in principle but the dashboard may still be reading the old paper-state checkpoint

### Punch list (concrete, ~1 day total)

| # | File | Change |
|---|------|--------|
| A1 | `src/sibyl/exchanges/alpaca/client.py:534` | Parse `asset_class` from response; emit Position with domain="equities" or "options" accordingly |
| A2 | `src/sibyl/positions/reconcilers/alpaca.py:94` | Read `pos.domain` (or `asset_class`) from the Position object instead of hardcoding "equities" |
| A3 | New file `src/sibyl/positions/reconcilers/alpaca_options.py` (optional) | Or split into a separate reconciler if A1 turns out to need different cadence/auth |
| A4 | `src/sibyl/ipc/message.py:40` | Add `asset_class: str \| None = None` to `PositionEntry` |
| A5 | OCaml `ipc/message.ml` | Mirror A4 — write asset_class through |
| A6 | `src/sibyl/monitoring/options_position_tracker.py` (or wherever the dashboard reads from) | Tag positions by asset_class when reading IPC |
| A7 | Dashboard `/api/portal/positions/ledger` | Already exists — verify it returns mixed equities+options once A1/A2 land |

**A1 + A2 unblock the dashboard immediately.** A4–A6 close the OCaml DX → Python loop for the *separate* options book.

**Verification:**
```bash
# After A1/A2 land:
uv run python -c "
from sibyl.positions.reconcilers.alpaca import AlpacaReconciler
r = AlpacaReconciler()
res = r.reconcile()
print(f'rows: {res.rows_seen}, errors: {res.errors}')
"
# Then:
psql -c "SELECT domain, count(*) FROM positions_ledger
         WHERE broker='alpaca' AND active GROUP BY 1;"
# Expect: equities and options rows
```

---

## 4. Futures — ADR-003 + ADR-004 already cover the strategic ask

### What's done

- **ADR-003 (2026-05-02)** — phased rollout, MarginGate at Layer 2.6, discriminated Instrument union, OCaml DX gets second life as futures execution backend in Phase 5
- **Phase 0 plumbing live**: futures_registry.py, instruments.py FutureInstrument, configs/futures_specs.json (19 contracts), configs/futures_margins.json, BacktestMtmDriver/BacktestMarginEnforcer/BacktestRollDriver
- **IBKR Gateway live on gmk** (bare-metal Xvfb + systemd, IbkrConnectivityMonitor, dashboard widget)
- **IBKR options chain enumeration + Greeks shipped** (last commit 9edd7051)
- **ADR-004 (today)** legitimizes multi-venue / multi-domain promotion

### What "OCaml DX-level sophistication" actually means for futures (and what ADR-003 says about it)

The futures audit you may have remembered conflated two things. Financial futures are linear: no Greeks, no SVI/SABR, no deep hedger surface needed. The *real* sophistication targets are:

- Term structure (curve fitting for ZB/ZN/ZF basket, contango/backwardation regime)
- Cost-of-carry / convenience yield (CL/NG, GC, MBT/MET basis)
- Roll yield + calendar spread analytics
- Cross-product margin offsets (correlation-based v1; SPAN deferred per ADR-003)
- TSMOM / carry-and-trend signals (Moskowitz-Ooi-Pedersen 2012; Bhansali et al. 2015)
- VIX term-structure carry → VRP harvester migrating from SPY puts to VX/VXM (Phase 3)

The OCaml DX engine **does NOT need to be repurposed for futures**. It will get its second life as the *execution backend* (Almgren-Chriss, Avellaneda-Stoikov for futures market-making) in Phase 5, but the alpha lives in cross-asset signal modeling, which is Python's home turf.

### Open futures items (not in ADR-003 explicitly)

| # | Item | Status |
|---|------|--------|
| F1 | Verify IBKR options Greeks pipeline writes to positions_ledger as `domain="options"` | unverified — check after Alpaca options A1/A2 land |
| F2 | Phase 1 paper soak gate — 4 weeks of MES paper trading with TSMOM signal before live | per ADR-003; not started |
| F3 | VRP harvester migration from SPY puts to VX/VXM futures | only realized-positive strategy → highest priority Phase 3 candidate |
| F4 | NHL/MLB/NFL "futures" (Stanley Cup, World Series, Super Bowl) — already exist as separate domain modules; rename to `events_market` to disambiguate from financial futures | low priority, but reduces grep collisions |

**Honest assessment:** the futures plan is sound, the engineering preconditions are mostly in place, and the only thing missing is *paper soak time*. Don't accelerate; let Phase 1 prove TSMOM works on MES before opening more contracts.

---

## 5. Technical Debt Triage (CTO posture)

Ranked by *blast radius if ignored*, not by lines of code.

### Tier 1 — load-bearing, address this quarter

1. **Equities v7 IC re-validation** (M5 above). Without this, every other equity decision is allocating against an unverified number.
2. **Economics 275-zombie unwinding** (M3). Either fix the settler matching, or close out manually and disable the trader until it works. A trader that opens and never settles is a leak no dashboard surfaces.
3. **Settlement → WS pipeline** (dashboard audit C3). The biggest doc-vs-code drift; the dashboard *says* it shows real-time fills and *doesn't*.
4. **Atomic halt writes** (dashboard audit #3 in their top-5). Race condition that hits in normal use.
5. **CSP `unsafe-inline` removal** (dashboard audit #1). XSS chain → ADMIN API key exfil.

### Tier 2 — productivity drag, address this month

6. Verify 14-daily-lessons-synthesis vs 16-daily-memory-sync (overlap?)
7. Verify 15-pipeline-audit cron entry (file exists, not in crontab)
8. Sportsbook tab + festina-page already shipped — needs end-to-end smoke test
9. AlpacaClient asset_class plumbing (A1–A6) — small lift now; pays for itself once OCaml DX trades options on Alpaca

### Tier 3 — design, address as part of next ADR cycle

10. Discriminated `Instrument` union refactor (ADR-003 §8) — touches every MarketClient. Not urgent, but the longer it waits the more mock test surface accumulates.
11. Per-domain Festina overlays (ADR-004 §3 implication) — when crypto goes live, do we re-implement ConvictionComposite per domain or generalize? Probably generalize, but worth designing before the second domain ships.
12. **`_archive` directory cleanup** in `deploy/claude-routines/_archive/` — not blocking, but creates ambiguity about which routines are live.

### Tier 4 — fine to leave

- The OCaml DX engine's parked-as-Greeks-library status. ADR-002+003+004 cover this; no action needed until a futures market-maker actually wants Avellaneda-Stoikov.
- Bybit perpetuals adapter (ADR-003 §5 conditional) — stays on the shelf until the MBT basis spike answers the question.

---

## 6. ADR Posture

**No new ADR required.** ADR-001..004 cover the strategic frame; today's plan is execution and discipline within them. Specifically:

- ADR-002 Festina discipline: in force ✓
- ADR-003 Futures overlay: in force, Phase 0 done, Phase 1 in progress ✓
- ADR-004 Multi-domain fan-out: in force as of today; **promotion gates are now the operator's daily decision surface**, not a one-time written gate

**One amendment candidate** — append to ADR-004 (or new ADR-005 if it grows) once the v7 re-validation lands:

> **§8 Re-validation requirement.** Any model whose alpha was used to justify a strategic pivot (currently: Equities v7) must be re-validated against the post-bugfix codebase before it continues to anchor strategic decisions. Re-validation includes: re-running the IC/IR/PBO computation on a fresh walk-forward, comparing against the pre-bugfix number, and recording the result in `models/registry.json` as `revalidated_at`. Pivots based on un-revalidated numbers expire 30 days after the first bug fix in their training pipeline.

Don't write this ADR speculatively — write it the day v7 either passes or fails the re-validation, so the wording is grounded in the actual outcome.

---

## 7. Execution Sequencing & Subagent Assignments

### This week (week of 2026-05-09)

| Day | Work | Tool |
|-----|------|------|
| Fri 5/09 (today) | Plan accepted; M1 + M2 (routines 18 + 19) implemented | code subagent |
| Sat 5/10 | M3 economics zombie investigation; A1 + A2 Alpaca options patch | operator + general-purpose agent |
| Sun 5/11 | Verify routines 18 + 19 fired and wrote correct lessons; M5 v7 re-validation kicked off | observation + code subagent |
| Mon 5/12 | M5 results in; if v7 IC drops materially, halt Festina until investigated | operator decision |

### Next two weeks

- F1 verify IBKR options → ledger
- M4 settlement→WS pipeline (largest item; budget 2 days)
- Routine 21 settlement-stream-health
- Routine 20 tripwire-postmortem
- Tier 2 cleanup: 14/15 routine reconciliation

### Subagent recipe

Three independent worktree agents can run in parallel:

1. **`general-purpose` worktree #1**: implement routines 18 + 19 (M1 + M2) — touches `deploy/claude-routines/` only
2. **`general-purpose` worktree #2**: A1 + A2 Alpaca options patch — touches `src/sibyl/exchanges/alpaca/client.py` + `src/sibyl/positions/reconcilers/alpaca.py`
3. **`general-purpose` worktree #3**: M3 economics zombie investigation — read-only diagnosis, recommends a fix in `src/sibyl/domains/economics/settler*` or wherever the unmatched contracts live

Run sequentially in main:
- M5 v7 re-validation (touches `src/sibyl/domains/equities/`, models/registry.json — too central for parallel)
- M4 settlement→WS pipeline (touches LiveEventBus + /ws/live + ops_dashboard.py — central)

---

## 8. What This Plan Does *Not* Do

For honesty:

- **Does not propose a new domain.** ADR-004 says fan-out is permitted; the user has more than enough surface area already. New domains compete with v7 hardening, which is the highest-EV work.
- **Does not propose live capital changes.** Production routing decisions are per-domain ADRs; this plan touches infrastructure, not allocation.
- **Does not promise Sibyl will make money in 30 days.** It promises *visibility into why it isn't*, which is the necessary precondition. The four most likely root causes (collapsed predictions, look-ahead leakage, execution costs > edge, paper-not-live) all become measurable once routines 18–21 are running and v7 is re-validated.
- **Does not relitigate ADR-002.** ADR-004 already amended it correctly; the operator made the right call.

---

## 9. The One-Line CTO Take

The Festina pivot is sound, the discipline patterns are correct, the multi-domain fan-out (ADR-004) is the right next move — but the entire structure rests on a v7 IC=0.139 number that hasn't been re-verified since the equities domain audit found 5 look-ahead instances and a collapsed-prediction bug. **Re-validate v7 first; everything else is downstream of whether the alpha is real.**
