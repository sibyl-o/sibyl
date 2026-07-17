I have enough. Writing the report.

---

# Cross-cutting IA review — Sibyl ops portal (23 pages / 4 groups)

## Verdict

**The Pulse redesign fixed the pages and left the *shell* lying.** Waves 0–3 did real work — the honesty band shipped, 4 of the 6 orphaned measurement surfaces got consumers, the color law is largely respected inside migrated pages. But every claim Pulse makes is contradicted by something outside Pulse's own `<main>`: by the masthead 100px above it, by the eight other verdict heroes, and by a sibling page reading the same data through a different threshold. **The IA's problem is no longer page count. It's that there is no shared source of truth for "what is going on right now," and 23 pages each invented their own.**

The 2026-07-10 audit's central proposal — *one sticky verdict masthead on every page* — is the one thing that did **not** ship, and it is the only thing that would have prevented what I found below.

---

## 1. Three defects that exist only between pages

### A. The masthead re-blends what Pulse just split — on all 23 pages

Pulse band 2 is titled, verbatim: `2 · HONEST MONEY — demoted below skill · split, never blended` (`pulse.txt`). Directly above it, in the sticky header rendered on **every one of the 23 pages**, is `NAV $980.7k`.

`$980.7k` **is the blended number.** `js/portal.js:840-841`:

```js
if (navData && navData.total_nav_cents != null) {
  nav = navData.total_nav_cents;
```

with the comment at `portal.js:825-826` stating the intent outright: *"NAV is now the WHOLE book — paper equity + live-broker cash + marked live positions."* `api/portfolio__nav.json`: `total_nav_cents: 98073818` = $980,738.18 = `paper_equity_cents 78596445` + `live_cash_cents 9972877` + `live_value_cents 9504496`. Paper is 80% of it. The masthead is the largest, most persistent, most-read number in the product, it is on screen while you read the band forbidding it, and per the controller's established finding, ~88% of the "live" remainder is Alpaca paper too.

`DAY P&L +$9.7k` is worse. `portfolio__nav.json`: `day_pnl_cents: 968785`, `day_pnl_source: "total"` (`portal_routes.py:3494`). The actual paper-book day P&L is `paper_day_pnl_cents: 13851` — **$138.51**. So the header's headline P&L is ~98.6% mark movement on broker-paper positions, presented unqualified next to a blended NAV. Every screenshot in this evidence set carries `topbarNAV=$980.7k` — all 23.

**This is not in the 171 findings.** No per-page agent could see it: the topbar lives in `index.html:47`, which belongs to no page. It is the single highest-leverage fix in this review — one number, one line, 23 pages.

### B. Nine verdict heroes, nine different answers, same minute

Every page got its own hero during Wave 1–3. Captured within ~80 seconds of each other on a Thursday during market hours:

| Page | clock | Hero verdict (literal) |
|---|---|---|
| pulse | 14:25:45 | `MEASURING` · "flywheel accruing on schedule" + ops band `0 halts / 0 failed units / 28/29 feeds fresh` |
| live | 14:24:59 | **`BREACH` · "1 gate tripped — trading is NOT clean"** |
| risk | 14:25:50 | **`BREACH — envelope exceeded`** |
| paper-trading | (recap) | **`DEGRADED` · "6 books stale writer — LiveTrader may be down"** |
| strategies | 14:25:57 | `ALL ARMED` · "17 strategies · 0 halted" |
| markets | 14:25:17 | `WARN` · "1 source outside cadence grace of 29" |
| futures | 14:25:15 | `OK — overlay honest and operational` |
| positions | 14:25:34 | `0 · CLEAN · ledger matches all brokers` |
| tomorrow | 14:26:05 | "no active halts — **tomorrow is unblocked**" |

Two pages scream BREACH. One says DEGRADED. Four say fine. **The flagship says fine.** These are not different facts — they are the same system, and no page reads more than its own slice.

The mechanism is verifiable: Pulse fetches nine endpoints (`pulse.html:277-285`) and **`/api/portal/risk-gates` is not among them.** `renderOps()` (`pulse.html:221-241`) has exactly four cells: halts, failed units, measurement-health, feeds-fresh. **Pulse is structurally incapable of showing a tripped risk gate, a stale paper-book writer, a halted strategy, or reconcile drift.** Its ops band answers "is anything broken?" with a hardcoded four-item checklist that omits the two conditions that were actually firing.

The hero substate compounds it. `pulse.html:257`: `text: published > 0 ? "…" : "flywheel accruing on schedule · not yet load-bearing"`. **"accruing on schedule" is a string literal**, printed whenever nothing has published — while band 1 immediately below reports `economics · NO WRITER`, `futures · NO WRITER`, `nfl · WIRED · AWAITING`, `nhl · WIRED · AWAITING`. Four of seven domains emit no series at all. "On schedule" is asserted by the template, never computed.

### C. The same 17 books, two thresholds, 96× apart

`live.html:618`:
```js
const stale = enriched.filter(e => e.age_s == null || e.age_s >= 86400).length;
```
`paper-trading.html:180`:
```js
return (row.domain === "equities" && usMarketClosed()) ? 7200 : 900;
```

**86400s vs 900s.** Thursday 14:26 New York — market open, so `usMarketClosed()` returns false and the threshold is 15 min. The six equities books are 31–37 min old (`live.txt`: `Equities 252d  31m`, `Equities 60d  37m`, …).

Result, on two *both-Pulse-migrated* pages, at the same moment:
- `live.txt`: `2 · WHAT'S TRADING — 16 live · 0 stale · 16 books` / **"all 16 books live & writing"**
- `paper-trading.txt`: **"DEGRADED — 6 books stale writer — LiveTrader may be down"** / `6 stale`

Live's 24-hour bound means **a paper daemon can be dead for 23 hours and Live will not flag it as an exception** (`live.html:620`: `isException = (e) => e.ks || e.age_s == null || e.age_s >= 86400`). Live is the first page in the TRADE group. It is the page an operator opens to ask "is it running?"

And `strategies.txt` renders `ALL ARMED · 17 strategies · 0 halted` for those same six books, because — per the confirmed survivor on that page — it reads state *files* and carries zero freshness signal. **Three pages, three verdicts, one set of books.**

---

## 2. Duplication inventory

Endpoints consumed by >1 page (computed over `pages/*.html`):

```
4  /api/data-freshness              [live, markets, paper-trading, pulse]
3  /api/portal/measurement-health   [live, paper-soak, pulse]
3  /api/portal/clear-killswitch     [live, settings, strategies]
2  /api/portal/rolling-ic           [alpha-health, pulse]
2  /api/portal/positions/ledger     [paper-trading, positions]
2  /api/portal/portfolio/nav        [live, pulse]
2  /api/portal/halts/active         [live, pulse]
2  /api/portal/units/failed         [live, pulse]
```

The load-bearing cases:

**Pulse band 2 ≡ Live §1, tile for tile.** `pulse.txt`: `PAPER NAV · SIMULATED / $786.0k / 17 paper books · exploratory, ghosted…` + `LIVE NAV · REAL CAPITAL` + `LIVE-CONFIRMED ALPHA P&L / $0`. `live.txt`: `1 · THE BOOK — total NAV, split paper vs live · never blended` and the identical three tiles. `pulse.html:203-216` and `live.html:305-330` are the same widget written twice — and they **already drifted**: Live's note reads `227 open positions` (paper+live summed, `live.html:359`), Pulse's reads `cash $99.7k · positions $95.0k`. Two hand-maintained copies of the honesty band is exactly how the honesty band dies.

**alpha-health is fully derivable from pulse + tomorrow.** Its three endpoints (`alpha-health.html`) are `domain-health`, `alpha-funnel`, `rolling-ic`. `tomorrow` consumes the `/api/portal/tomorrow` composite whose keys are `['opportunities','festina','domain_health','alpha_funnel','halts','promotion_queue','autonomous_activity']` — it renders `domain_health` at `tomorrow.html:399` and **never renders `alpha_funnel` at all** (zero grep hits; dead payload weight). Pulse band 1 renders `rolling-ic`. So: alpha-health §1 (`PER-DOMAIN STAGNATION SCORECARD`) restates tomorrow §1's `HEALTH / MODEL AGE / PROM 7D / ANOM 7D` columns from the identical source; alpha-health §3/§4 (`ROLLING RANK IC · 12 MONTHS` / `PER-DOMAIN STATUS`) restate Pulse band 1. **alpha-health contributes one unique widget** (the funnel), and Pulse already ships a crypto-only version of it (`CRYPTO RESEARCH FUNNEL 3.89M → 541K → 5`).

**Six equities books, byte-identical, on five surfaces.** `portfolio__nav.json.breakdown.paper`:
```
"Equities 120d": 2534565, "Equities 250d": 2534565,
"Equities 90d":  2534565, "Equities 252d": 2534565,
"Equities 30d":  2545529, "Equities 60d":  2547302
```
**Four identical to the cent** — $101,382.60 of the $786.0k "paper NAV" is one portfolio counted four times. `risk.txt` §4 shows the same four with identical `Δ WINDOW +$202.02` and identical `DRAWDOWN 3.28%`, *plus* a seventh `equities  $98.8k  23 samples` row on top. These rows render on **live §2, paper-trading §2, paper-trading §4 (`4 · EQUITIES · MULTI-HORIZON`), risk §2, risk §4, strategies §1** — six panels, five pages. Quick-win #03 ("dedupe the quadruple-counted equities value ledger") and #07 ("collapse 6 equities-horizon dupes") are **NOT DELIVERED**; they were only hidden from Pulse.

**Seven mutually-inconsistent totals labelled "NAV" are simultaneously reachable:** `$980.7k` (topbar), `$786.0k` (pulse/live paper), `$194.8k` (pulse/live live), `$785,961.3` (paper-trading: *"backend NAV $785,961.3 (includes hidden rows)"*), `$883,851` (risk §4 `TOTAL`), `$135,440` (risk stress `NAV $135440`), `$95.3k` (positions `MARKET VALUE`). The risk page has been forced to write an *apology into its own subtitle*: **"NAV here = at-risk marketable-contract exposure (priced open positions), not the whole-book NAV in the topbar"** (`risk.txt`). When a page must disclaim the header to be understood, the IA has failed, not the page.

**The masthead duplicates itself.** `worklist.json` has `n_items: 1`. `portal.js:875-879`: `nextItem = items.find(i => ACTIONABLE.has(i.action)) || items[1] || alertItem`, with `ACTIONABLE = {approve, clear, restart, backfill}` — and the one item's action is `"investigate"`. So both cells render the same string: `ALERT settlement_loss → EXPLAIN (anomaly)` / `NEXT investigate settlement_loss → EXPLAIN (anomaly)`. **Two of five masthead cells, on all 23 pages, say the same thing twice** whenever the worklist is short or non-actionable — i.e. the normal case.

---

## 3. Grading the 2026-07-10 proposal

| Proposal | Grade | Evidence |
|---|---|---|
| Surface the 4 orphaned measurement endpoints | **B+** | `crypto-flywheel`, `paired-vs-control`, `kill-recommendations` all now render — in Pulse band 1. `/api/portal/pnl/by-sleeve` **still has zero consumers** (`status: "not_tracked"`). "Sleeve" went 0 → 6 mentions, *all six in `pulse.html`.* Surfaced on one page ≠ in the IA. |
| #01 PAPER watermark + split $0 live alpha from the hero | **HALF** (as controller established) — and **the masthead defeats what was left**: `$980.7k` blended on all 23 pages. |
| #02 measurement-health = FAIL on the front door | **A** | `pulse.txt`: `measurement: FAIL` in both hero and ops band, correctly framed *"plumbing trust, not a trading breach"*. This one is clean. |
| #03 dedupe quadruple-counted equities ledger | **F** | Four books at exactly `2534565` cents, live in `portfolio__nav.json` today. |
| #04 fix false "reconciled 35d" hero | **F — inverted** (controller): false alarm → false all-clear. |
| #05 sports: model's own EV; kill false ODDS_API_KEY banner | **UNVERIFIED** — sports findings are all in the `unverified` bucket. |
| #06 skeleton loaders | **A-** | Every page paints a hero synchronously (`READING…` at `live.html:272`, `paper-trading.html:190`). Genuine. |
| #07 drop settlement-mirror ghost + collapse horizon dupes | **SPLIT** | Ghost: **done** — `paper-trading.txt`: *"16 books (17 total — 1 settlement mirrors hidden)"*. Dupes: **not done** (above). |
| **IA: 23 → 13 pages** | **F** | Still 23. Zero pages retired. `tomorrow` — which the audit named for retirement — is not only alive, it is #2 in DECIDE with a `g o` hotkey. |
| **Sticky verdict masthead on every page** | **F — inverted** | What shipped is a *money* masthead plus **nine independent per-page verdicts that contradict each other** (§1B). The proposal existed precisely to prevent this. |
| Kill-recs as omnipresent inbox drawer | **F** | It's a static tile on one page. The nearest thing to an inbox is the 2-cell worklist that prints itself twice. |
| Color law: red = BREACH only | **C** | Honored *inside* migrated pages. But 7 pages carry a `pre-pulse` chip whose own tooltip says **"legacy color semantics apply"** (`portal.js:342`) — the IA formally announces that the color law you learned on Pulse does not apply on a third of the product. And `risk.txt` prints red `BREACH — envelope exceeded` over a book that is paper by construction (confirmed survivor). |

**Net: the Waves shipped the *typography* of the redesign and skipped its *architecture*.** Every graded-A item is a within-page rendering change. Every graded-F item is a cross-page structural change.

---

## 4. Is Pulse sufficient as a daily driver?

**No — and it fails on the first of the operator's three questions, not the third.**

The operator's loop is: *is anything broken → is it costing money → what do I do.*

1. **"Is anything broken?"** — **Pulse cannot answer.** It doesn't fetch `risk-gates` (`pulse.html:277-285`). Its ops band is four hardcoded cells. At 14:25 it read `0 halts · 0 failed units · 28/29 feeds fresh` while Live read BREACH, Risk read BREACH, and Paper read "LiveTrader may be down."
2. **"Is it costing money?"** — **Pulse answers correctly, then the masthead overrides it.** Band 2 is right in shape; `$980.7k` above it is wrong in substance.
3. **"What do I do?"** — **Pulse doesn't try.** No action lives on it. The answer is on `recommendations` (13 orders, `DISPLAY-ONLY`), which is a third page in a group of three.

Pulse is a beautifully-built **flywheel-status board** wearing a daily-driver's nav slot. Band 1 (seven skill tiles + funnel + kill board + falsification bar) is ~70% of its pixels and answers a question the operator asks **weekly at most** — the falsification bar itself says `first p-values ~2026-08-19 · not yet load-bearing`. D-34 does not change between refreshes. Meanwhile the thing that *does* change every 30 seconds — a gate tripping 148 times a day (`risk-gates.json`: `PositionLimits trips_recent: 148`, `last_trip_ts` 1.5 min before capture) — has no cell.

---

## 5. My list

I am not proposing 13 pages. Page count is a symptom. **Fix the shell first; the merges then become obvious and cheap.**

### Tier 0 — the shell (do these before touching any page)

1. **Split the masthead NAV.** `index.html:47` + `portal.js:840`. Render `PAPER $786.0k · LIVE $194.8k` (ghost the paper half with the existing `.ghost` class), or — better — replace it entirely with the load-bearing number: `LIVE-CONFIRMED ALPHA $0`. Never `$980.7k` again, anywhere. Same for `DAY P&L`: `+$9.7k` at `day_pnl_source: "total"` must be labelled or split. *This is a one-file change that fixes 23 pages.*
2. **Build the sticky verdict the 2026-07-10 audit asked for — server-side.** One endpoint (`/api/portal/verdict`, added to `docs/api/portal_openapi.yaml`) that fuses halts + risk-gates + book-writer age + failed units + reconcile freshness + measurement-health into **one** severity-ranked state, and one masthead cell that renders it on all 23 pages. Then **delete the nine per-page hero state machines** and have each page render the shared verdict plus its own *detail*. §1B is not nine bugs; it is one missing abstraction, nine times.
3. **Hoist the staleness threshold into that endpoint.** `live.html:618`'s 86400 and `paper-trading.html:180`'s 900/7200 must not both exist. Keep paper-trading's (it is the considered one — it models market hours; the comment at `:156-164` shows the thinking) and make Live consume it.
4. **Extract the honesty band into one widget** (`js/widgets/money-split.js`), consumed by Pulse and Live. Two copies already drifted (`227 open positions` vs `cash $99.7k · positions $95.0k`).
5. **Fix `ALERT`/`NEXT` duplication** (`portal.js:879`): if `nextItem === alertItem`, render one wide cell, not two identical ones.

### Tier 1 — merge (7 pages → 3)

6. **`alpha-health` → DELETE.** Fully derivable: `rolling-ic` ≡ Pulse band 1; `domain-health` ≡ `tomorrow` §1; `alpha-funnel` is its only unique widget and `tomorrow` already fetches it and throws it away. Move the funnel into Pulse band 1 (generalize the crypto-only one). Frees `g h`. *Pre-Pulse page, zero unique data, negative maintenance value.*
7. **`paper-soak` + `promotion` → one page, "Promotion."** Both answer "can a challenger be promoted?" `paper_soak` is the gate clock; `promotion-candidates`/`promotion-gates` is the verdict. They currently disagree in the operator's face: paper-soak says crypto is `READY_FOR_APPROVAL`, promotion says `crypto_20260704_1900 → BLOCK`. Same question, two pages, opposite answers. Merge and let the conflict resolve on one screen. Fold in `tomorrow` §2 (`FESTINA & PROMOTION`) while you're there.
8. **`tomorrow` → merge into `recommendations`, retire the slug.** `tomorrow.txt` is 3.6KB. Its hero (`CAN I TRADE TOMORROW MORNING? 56 candidates`) is contradicted by its own table: `equities 0, crypto 0, economics 0, weather 0, nfl 0, nhl 0` — all 56 are MLB, and the top contract's edge is **`-37¢`**. Its §2 duplicates promotion; its §1 duplicates alpha-health; its §3 is a systemd timer list that belongs in OPERATE. The 2026-07-10 audit was right to name it for retirement.
9. **`strategies` → merge into `paper-trading`.** Same 17 books, same domains, and `strategies` is the *less* truthful of the two (`ALL ARMED` vs `6 stale writer`). Keep `paper-trading`'s freshness model; take `strategies`' halt buttons.
10. **`risk-lens` → demote to a `risk` section, or delete.** `risk-lens.txt` renders **nine consecutive `+$0.00`** off a *6-day-stale* IPC artifact rendered as status ok (confirmed P1), and the zeros paint green because the predicate is `< 0 ? neg : pos` (confirmed P2). Its only live content is the copula table (`ν = 17.297`, self-described `Observability only — does not gate trading`) and the de-lever roster. Both are `risk` sections. Pre-Pulse.

### Tier 2 — delete

11. **Workspaces → delete (371 lines + endpoint).** `js/workspaces.js` persists `{version, active_page, sidebar_collapsed, filters, time_ranges, detached_widgets, captured_at}` (`:31-40`). After ~2.5 months in production, `api/workspaces.json` contains exactly one entry: `{"name":"sample","state":{"layout":"grid","panels":[1,2,3]},"created_at":"2026-05-03"}` — **a test fixture that doesn't even match the schema the code writes.** Zero real usage. There are now **four** ways to navigate 23 pages (sidebar, `g <key>`, ⌘K, Ctrl+1..9); the fourth has one user and it's a unit test. Navigation affordances multiplying is the symptom of too many destinations, not the cure.
12. **Kill the ten zero-consumer endpoints, or wire them.** Verified by grepping every `pages/*.html`, `js/**/*.js`, `index.html` for both URL and composite-key forms:
    `/api/portal/pnl/by-sleeve`, `/api/portal/deep-hedger`, `/api/portal/feature-starvation`, `/api/portal/handler-errors`, `/api/portal/listener-health`, `/api/portal/chatops/routine-log` (**80KB payload**), `/api/portal/dispatch/list` (**100KB**), `/api/portal/dispatch/stats`, `/api/portal/lessons/embeddings_status`, `/api/portal/paper-book/summary` (4.8KB, real data).
    **The 2026-07-10 audit's headline — "the measurement shipped, the dashboard never looked at it" — was not fixed. It was relocated.** Three of these are load-bearing to the ADR-021/023 honesty story: `feature-starvation` is CLAUDE.md's named tripwire ("surfaced read-only at `/api/portal/feature-starvation`" — it is surfaced to *nothing*), `pnl/by-sleeve` is Phase-0 sleeve attribution, `deep-hedger` is an ADR-012 endpoint CLAUDE.md lists as shipped.

### Tier 3 — the group taxonomy

**DECIDE/TRADE/MONITOR/OPERATE does not match the operator's loop, and the loop it does match is the *engineer's*.** The operator asks *is anything broken → is it costing money → what do I do*. The nav answers *decide → trade → monitor → operate*, which is a lifecycle, not a triage order — and it puts the "is anything broken" answer in **group 3 of 4**, split across nine pages that disagree.

After Tier 0 (verdict in the masthead), the grouping barely matters — the shell answers Q1 everywhere, and the groups become drill-downs. If you restructure anyway, the honest split is:

- **NOW** (Q1+Q2): Pulse, Live, Positions, Risk
- **ACT** (Q3): Recommendations, Promotion, ChatOps
- **EVIDENCE**: Models, Markets, Audit, Festina, Futures, Paper, Sports
- **ENGINE**: CI/CD, PRs, Synthesis, Settings

That's 18 → 4 groups with 12 destinations after the Tier-1 merges. But **do not do this before Tier 0.** Reshuffling nine mutually-contradictory verdicts into four groups produces four contradictory groups.

### Explicitly NOT proposed (prereg §2026-08-19 is binding)

I am **not** proposing a paired-vs-control forest plot or a sleeve stats panel. The 2026-07-10 audit asked for both; both are illegal below `min_publish_obs: 30`, and every sleeve in `paired-vs-control.json` is at `n_obs: 5` with `published: false`, `q_value: null`, `bh_significant: null`. **The writer's nulling is correct — do not "fix" it.** What Pulse already does is the right form and should be the template: `FALSIFICATION BAR · VS 1/N — 0 / 11 published · furthest sleeve 5/30 obs · not yet load-bearing`. That publishes **accrual and maturity, never the interim estimate.** If a sleeve panel is ever built, it must show `n/30` and nothing downstream of it. Same for `kill-recommendations`, which Pulse correctly stamps `OBSERVE-ONLY` — note `butterfly` shows `psr: 5.5e-06` at `n_obs: 5` with a 121.8% drawdown; that is a number that must never acquire decision authority on a dashboard.

---

## 6. What I could not determine

- **Whether the merges are safe for the 7 unverified pages.** All 39 findings for `sports`, `chatops`, `cicd`, `prs`, `settings`, `synthesis` and one on `alpha-health` are in the `unverified` bucket. My Tier-1 list deliberately touches none of them except by grouping. `sports.html` is **1,951 lines** — the largest page in the portal — and I have no verified read on what's inside it.
- **Whether `live`'s 86400 threshold was deliberate.** `paper-trading.html:156-164` carries a dated rationale comment for its choice; `live.html:618` carries none. I read the divergence as drift, but it could be an intentional "book abandoned" vs "writer late" distinction that was never labelled. If so, the labels are wrong, not the numbers — Live must not print "all 16 books live & writing" under a 24h bound.
- **Why `live` rendered `BREACH · 1 gate tripped` when `risk-gates.json` shows all nine layers `currently_tripped: false`.** Best explanation: transient — `PositionLimits.last_trip_ts` is 90s before capture with `trips_recent: 148`, and the page render and the API capture are separate fetches. I could not confirm this from frozen evidence. **It sharpens the IA point either way**: a gate that trips ~148×/day drives Live's hero to BREACH routinely, and Pulse — which never reads that endpoint — will report all-clear through every one of them.
- **The real prod value of `ALPACA_PAPER`** — same limit the controller hit. Doesn't affect any conclusion here; the masthead blend is a defect at `$980.7k` regardless of which side of the split the Alpaca money belongs on.
- **Which of the 32 empty / 21 partial panels (of 212) are genuinely dead vs. captured mid-load.** `scripts/dashboard_visual_audit.py` is established-unreliable as a liveness oracle, and 13 of 23 pages have no DOM assertions in `configs/dashboard_visual_assertions.yml`. I did not attempt a per-panel liveness census; a delete list built on that data would be built on sand.