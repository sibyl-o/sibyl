I have what I need. Writing the report.

---

# Delivery vs. Promise — grading the 2026-07-10 audit against what shipped

**Source of truth:** `/Users/dro/rice/sibyl-dashreview` @ `9d021b84`. Every claim below cites that tree, a literal line from the frozen prod render, or a field from the frozen API payloads.

---

## 0 · The one document that explains the whole scorecard

Before grading anything, read line 11 of the spec the audit became:

> `docs/superpowers/specs/2026-07-10-portal-pulse-redesign-design.md:11-12`
> *"The redesign is **presentation-only**: zero endpoint, data-semantics, or measurement changes. Every page keeps its data, actions, and slugs; it changes what the eye meets."*

That single sentence is the answer to the meta-question, written by the team, approved by the operator, six days before this review. **The 2026-07-10 audit produced two kinds of findings — data-semantics bugs and presentation bugs — and the spec written from it scoped in the presentation half and scoped out, in writing, exactly the half that was load-bearing for honesty.** Waves 0–3 then executed that spec with real discipline (`git log --oneline --since=2026-07-10 -- src/sibyl/monitoring/`: every Wave commit is titled `feat(dashboard): Wave N — <page> to the Pulse design system`; not one touches `positions/`, `nav.py`, or a reconciler).

So "the form shipped, the substance didn't" is **not a delivery failure. It is the delivered scope.** The team did what it wrote down. The defect is in the scoping decision, and it is the most important thing on this page.

---

## 1 · Scorecard

| # | Promise | Grade | One-line basis |
|---|---|---|---|
| 01 | PAPER watermark + split `$0 live alpha` from blended NAV hero | **HALF-DONE** *(est.)* | Band shipped verbatim; `live:` still means broker-connected. **Plus: the topbar re-blends it on all 23 pages** — new, §3 |
| 02 | Surface measurement-health = FAIL on the front door | **DELIVERED** (with a hole) | `pulse.txt:144` `measurement: FAIL`, twice on the page. But `bracket_coherence` has **zero** renderers, and Soak self-contradicts |
| 03 | Dedupe the quadruple-counted equities value ledger (~$327 phantom) | **NOT-DONE — and correctly so** | Diagnosis was wrong; 3 independent verifiers refuted the mechanism. Real defect is different — §2.3 |
| 04 | Fix false "reconciled 35d" hero | **OVERCORRECTED** *(est.)* | False alarm inverted into false all-clear |
| 05 | Sports: model's own EV; kill false `ODDS_API_KEY` banner | **Banner: DELIVERED. EV: NOT-DONE — and the form-fix made it worse** | §2.5 |
| 06 | Skeleton loaders — end the 5-9s blank LOADING | **HALF-DONE (16/23) — and it blinded the oracle** | §2.6 |
| 07 | Drop settlement-mirror ghost + collapse 6 equities-horizon dupes | **Ghost: HALF-DONE (2 pages, not the ledger). Dupes: NOT-DONE, correctly** | §2.7 |
| IA | 23 → 13 pages · kill-recs drawer · retire `tomorrow` | **NOT-DONE — silently dropped** | §2.8 |

---

## 2 · The grades

### 2.2 · #02 measurement-health on the front door — **DELIVERED**, and it's the redesign's best work

It shipped, twice, and correctly:

- `render/pulse.png` — hero, top-right, red: `measurement: FAIL`, beside `D-34 to first published p-value`.
- `render/pulse.txt:144-145` — Band 3 · OPS: `measurement: FAIL` / `plumbing trust, not a trading breach`.
- `pages/live.html:429-449` — a fail-soft pill whose comment is exactly the right instinct: *"an honesty pill going blank on a transient fetch blip is worse than saying it couldn't read."*

And red here is **law-conformant**, contrary to my brief's summary: `spec:28` defines `--breach` as *"breach ONLY — halts, kills, tripped limits, **measurement FAIL**"*. The spec anticipated this. Same for the red `2 kills` (`kills` is enumerated). The color law is looser than the brief's shorthand, which is why the panel refuted several "red-law violation" findings.

**But three things undercut it, and one is a correction to your brief.**

**(a) Your brief's premise is stale.** At `9d021b84`, the front-door FAIL is **not** driven by `bracket_coherence`. PRs #1333/#1339 fixed the re-emission dedup and demoted it. `api/measurement-health.json` at capture:

```
bracket_coherence: [{"domain":"crypto", "n_incoherent":554, "worst_sum_p":6.588, "status":"warn"}]
```

The **only** `fail` in the entire payload is `weather_v2`:

```
[fail] stale_open: 609 open prediction(s) aged past the 2d weather resolution window
       (oldest 17.0d) and never settled — a settlement-stream drop; these predictions
       are permanently un-scored (> 10 rows or > 5% of 500 settled).
```

The front door's red pill is a **weather settlement-stream leak**, not a crypto partition problem. The controller's crypto forensics remain valuable but no longer explain the pill.

**(b) `bracket_coherence` renders nowhere.** `grep -rn "bracket_coherence" pages/` returns exactly one hit — a *code comment* at `live.html:426`. The field is computed on every request, ships in the payload, and no page on the dashboard displays it. The word "sleeve" appearing 0× in the old frontend was the audit's most quoted line; `bracket_coherence` is its successor.

**(c) The one page that does render the detail contradicts itself on the same rows.** `render/paper-soak.txt`:

```
:125  weather_v2 v2   weather   crps: —   —   1   5.1x   98   0   609   0.0d   FAIL
:132  weather         1183      500       683      609    42%   ✓   PASS
```

Seven lines apart, the identical **609 aged-open rows** render as `FAIL` and as green `✓ PASS`. The front-door pill's own tooltip says *"Open Soak (g p) for detail"* — and Soak's detail argues with itself. (Credit where due: the invariant chips *are* per-status colored with the message on `title` — `paper-soak.html:183-186` — so the reason is reachable on hover. It is not absent, just not scannable.)

### 2.3 · #03 the "~$327 phantom" — **NOT-DONE, and the audit was wrong**

I could not locate the original `$327` figure's provenance and won't reconstruct it. What I can grade is the mechanism, and it is the most instructive item on the list: **three independent adversarial verifiers refuted it** (`merged_findings.json` → refuted, 3/3 votes), with evidence I re-checked:

- Distinct state files — `ops_dashboard.py:396,422` globs `equities_value_*d_ledger.json` behind an explicit `seen_files` dedup set that **already exists** (and whose comments cite the *2026-06-06* and *2026-06-09* audits, i.e. it predates this one).
- Distinct write timestamps, distinct start dates, distinct trade counts (206/210/210/**348**).
- The convergence is *forced*: `horizon` = `max_holding_days` is a force-exit cap. On books opened 2026-07-08, no 90/120/250/252-day cap can have fired. The sole differentiating lever is **inert**, so identical holdings are the necessary outcome — and 30d/60d, whose caps *have* bound, genuinely diverge.

The audit saw four identical numbers and inferred a read bug. It was a **physics** result. Shipping the prescribed dedupe would have destroyed the real signal (252d runs 348 trades at −0.09 Sharpe vs 120d's 210 at −0.04). Not shipping it was correct.

**But the audit's instinct was right and its diagnosis was wrong, and nobody re-derived the instinct.** `api/portfolio__nav.json → breakdown.paper` shows six equities books at `2534565 / 2534565 / 2545529 / 2547302 / 2534565 / 2534565` — **$152.3k of "paper diversification" that is one $25k strategy plus five copies**, summed into the hero as if it were six. The honest fix is not dedupe. It is a cohort label stating that these horizons are **convergent until their cap binds**, and *when* each lever first becomes live (90d on an 8-day-old book ⇒ ~2026-10-06). That is a data-semantics fix. It was out of scope.

### 2.5 · #05 sports — banner **DELIVERED**; EV **NOT-DONE**, and the fix made it worse

The banner half shipped, same-day, and honestly:

```
1130ba69  2026-07-10  fix(dashboard): sports banner — stop falsely blaming
          'ODDS_API_KEY not configured' (key IS set on gmk); state the real
          cause (no odds-feed reference for current games) (#1256)
```

`render/sports.txt`: *"Sportsbook consensus unavailable — no sportsbook reference for the current games (offseason, no matched market, or the odds feed returned nothing); showing model-vs-market only."* Clean. Graded DELIVERED.

The "show the model's own EV" half is where this gets ugly. The `Mdl` column and the `K↔M` pip **were never missing** — `git log -S'model_prob'` → `dbf588e5`, *2026-05-09*, two months before the audit. The column has always been there. What the audit actually diagnosed was that the page depended on an absent sportsbook. The redesign's answer was to fall back to model-vs-market. Here is the fallback, live:

```
NYM@PHI YES NYM   T-4h44m   ASK 46   SBK —   MDL 50.0   K↔M +4.0   EV¢ —   EV% —
LAD@NYY YES NYY   T-1d4h    ASK 49   SBK —   MDL 50.0   K↔M +1.0   EV¢ —   EV% —
PIT@CLE YES PIT   T-1d4h    ASK 47   SBK —   MDL 50.0   ...
```

`MDL 50.0` on every row is the starved `0.5`/conf-0 stub. So `K↔M ≡ 50 − ask` — a **deterministic restatement of the market price**, rendered in cyan as an edge, and the hero counts them: *"22 edges"*.

This is the single cleanest instance of the pattern in the review. **The em-dash was honest. The `+4.0` is not.** Falling back from a missing reference to a model with no opinion, and painting the result as edge, is strictly worse than the state the audit complained about. The `SBK`/`EV¢`/`EV%` columns correctly render `—` when their input is absent; the `MDL` column does not, because a starved stub returns `0.5` rather than `null`, and the frontend cannot tell the difference. That is a data-semantics defect — the model must return `null`, not `0.5` — and it was out of scope.

### 2.6 · #06 skeletons — **HALF-DONE (16/23), and it blinded the only oracle**

Skeleton/`READING` markers per page (`grep -c "skeleton\|renderLoading\|READING\|pu-skel" pages/*.html`):

```
cicd 11 · live 8 · paper-trading 6 · festina 5 · strategies 4 · prs 4 · chatops 4 · audit 3
promotion 2 · futures 2 · tomorrow 1 · recommendations 1 · positions 1 · markets 1
synthesis 0 · sports 0 · settings 0 · risk 0 · risk-lens 0 · pulse 0 · paper-soak 0 · models 0 · alpha-health 0
```

It correlates almost perfectly with migration: **6 of the 7 Wave-4 stragglers have zero** (models, risk-lens, alpha-health, paper-soak, synthesis, settings). And it landed where it mattered — `cicd`, the 5.35s page, got 11. Directionally good work.

**The sting is second-order, and it is the sharpest cross-cutting point available on this quick win.** `scripts/dashboard_visual_audit.py:596-599`:

```js
const t = r.innerText || '';
if (t.startsWith('Loading {page_name}')) return false;
return t.length > 100;
```

The predicate is *"not the literal string `Loading <page>` **and** ≥100 chars."* A skeleton **satisfies both, instantly**. Before Wave 0, a stalled page was blank or said `Loading <page>` — and the oracle caught it. **Shipping skeletons converted the one failure mode the oracle could detect into one it structurally cannot.** Combine that with the hardcoded `timeout=2000` on the only in-page XHR wait (`:609`) whose exception is swallowed (`:610 except PlaywrightError: pass`), and the audit tool now reports `ok` for any page that renders a skeleton within 2.25s — which, after #06, is all of them.

QW#06 made the dashboard look better *and* removed the ability to know whether it works. Nobody noticed because nobody owns the oracle.

### 2.7 · #07 — ghost **HALF-DONE**; dupes **NOT-DONE, correctly**

The settlement-mirror ghost was hidden — **client-side, on two pages**:

- `paper-trading.html:383` — *"Drop settlement-mirror ghost books (e.g. `weather_v2_settled_contracts`)"* → renders `2 · ALL PAPER BOOKS — 16 books (17 total — 1 settlement mirrors hidden)`
- `live.html:591` — same comment, same filter.

Meanwhile the ledger still carries it. `api/portfolio__nav.json`:

```
breakdown.paper.weather_v2_settled_contracts: 0
n_paper_books: 17
```

And Pulse — the flagship, the page that defines the honesty band — still says it: `render/pulse.txt:131` **"17 paper books"**. So the ghost was papered over on two of three consumers while the producer keeps emitting it and the flagship keeps counting it. Two pages say 16, one says 17, the API says 17. **This is #07 in miniature: the fix was applied at the pixel, twice, instead of at the field, once.** (It also produced the P3 survivor "Section 1 says 17 paper books, section 2 says 16 books, one screen apart.")

The dupes half: NOT-DONE, correctly — see §2.3.

### 2.8 · IA proposal (23→13, kill-recs drawer, retire `tomorrow`) — **NOT-DONE, silently dropped**

Not deferred. **Dropped without a trace.** `grep -n -i -E "\b13\b|consolidat|retire|drawer|inbox|cluster"` over the 620-line spec returns **zero** hits on any of it. The spec's own framing (`:9`, `:12`) contradicts it outright: *"Restyle and relayout the entire ops dashboard (**22 pages** + shell)"* and *"Every page keeps its data, actions, and **slugs**."*

Live state (`render/sports.txt:22-64`): **23 nav items** in 4 clusters — DECIDE(3) / TRADE(6) / MONITOR(9) / OPERATE(5). `tomorrow` is alive at DECIDE #2 (`g o`). Kill-recs is one tile on Pulse, not a drawer.

And the clustering that *does* exist is not credit for this audit — `git log -S'OPERATE' -- index.html` → `14fdda10 (#1039)`, a prior overhaul. The IA proposal has a **0% delivery rate and left no artifact**. If you want it, it needs to be re-proposed from scratch; nothing carried forward.

---

## 3 · What the per-page agents structurally could not see: **the topbar re-blends the split**

This is new, it is P0, and no per-page reviewer could have found it because the topbar belongs to no page.

Look at `render/pulse.png`. Six hundred pixels below the topbar, Pulse renders the honesty band the audit demanded, verbatim:

```
:127  2 · HONEST MONEY
:128  — demoted below skill · split, never blended
:130  $786.0k   PAPER NAV · SIMULATED
:133  $194.8k   LIVE NAV · REAL CAPITAL
:136  $0        LIVE-CONFIRMED ALPHA P&L
```

And in the topbar, on that same screenshot, persistent across **all 23 pages**:

```
SIBYL   NAV $980.7k   DAY P&L +$9.7k
```

`$786.0k + $194.8k = $980.8k`. It is not an approximation — `api/portfolio__nav.json`:

```
total_nav_cents:    98073818     ($980,738.18 → "$980.7k")
paper_equity_cents: 78596445
live_cash_cents:      9972877
live_value_cents:     9504496
                    ──────────
78596445 + 9972877 + 9504496 = 98073818   ✓ exact
```

The blend is **deliberate and documented**. `js/portal.js:825-826`:

> *"NAV is now the WHOLE book — paper equity + live-broker cash + marked live positions — from `/api/portal/portfolio/nav` (the ledger the topbar used to ignore)."*

The topbar was *changed* to blend. It "used to ignore" the live ledger; someone fixed that. So the same redesign era shipped a band that says **"split, never blended"** and a chrome element that blends — and the chrome wins, because it is above the fold, it is on every page, and it is the number an operator glances at.

The day-P&L is worse. `day_pnl_cents: 968785` (`day_pnl_source: "total"`) → `+$9.7k`. But `paper_day_pnl_cents: 13851` — **$138.51**. So **98.6% of the topbar's headline day-P&L is live-marked movement**, of which the Alpaca *paper* account is the bulk (`live_cash live:equities-alpaca 9972877` + `live_value live:equities-alpaca 7129924` = **$171,028.01**, or **87.8%** of the "real capital" $194,773.73). The number an operator watches all day is a paper account's mark-to-market, labeled as the book.

**The honesty band is defeated by the chrome that frames it, on the very page that renders it.** Fix the ledger label (`reconcilers/alpaca.py:48`) and both die at once. Fix the band only, and the topbar keeps lying.

---

## 4 · Is form-without-substance a pattern? Yes — and it is worse than neutral

Across all seven, the sort is clean:

| Kind of promise | Grade |
|---|---|
| **Presentation** — #02 surface a status, #06 skeletons, #07a hide a ghost, #05a rewrite a banner | **Shipped, fast, well** |
| **Data-semantics** — #01 ledger label, #03 ledger truth, #04 freshness derivation, #05b model null-vs-0.5 | **Not shipped, or shipped as a pixel patch** |
| **Structural** — the IA | **Dropped without a trace** |

The correlation is 1.0, and the spec (`:11`) predicted it in advance. This team executes presentation work at a high standard — Wave 0's color law is genuinely good, the fail-soft comment at `live.html:434` is the right instinct, and the **falsification bar is a better answer than the audit's own question** (the audit demanded a paired-vs-control forest plot; the team shipped `0 / 11 published · furthest sleeve 5/30 obs · first p-values ~2026-08-19 · not yet load-bearing` — prereg-legal accrual with zero interim estimates, ADR-023 invariant 5 respected. That is a *better* design than what was asked for, and it should be said out loud).

**The lesson is not "they're lazy about data." It is that "presentation-only" is not semantics-neutral when the presentation makes a truth claim.**

A pure restyle over a correct ledger is safe. A pure restyle over a *wrong* ledger **increases harm**, because the entire value of the new visual language is that it is trustworthy. Consider what the redesign actually did to the $194.8k:

- **Before:** a number in an undifferentiated blob. Low credence. An operator squints at it.
- **After:** `$194.8k` in 28px, labeled `LIVE NAV · REAL CAPITAL`, under an eyebrow reading *"honest money — demoted below skill · split, never blended"*, adjacent to a deliberately-ghosted paper card and a reserved-green `$0` that the page explains is *"the load-bearing number, shown big because the honesty is in showing it."*

**The best-designed panel on the dashboard is the most damaging one, and it is damaging *because* it is well-designed.** Every honesty affordance — the ghosting, the split, the scarce green, the reserved red — is credence machinery, and the redesign pointed all of it at a number that is 87.8% paper. Same for `MDL 50.0` (typography made a stub scannable), and for `measurement: FAIL` (a well-placed pill pointing at a page that contradicts itself).

Presentation-only is a safe scope **only when the underlying claim is already true.** Nobody checked that precondition, because checking it was defined as out of scope by the same document that declared the scope.

---

## 5 · How to sequence UI-vs-data — the rule I'd put in the plan

Not "data first, always." That's unaffordable and wrong — Waves 0–3 delivered real value and shouldn't be undone.

**The rule: a presentation change may not increase the credence of a claim whose truth has not been verified in the same PR.**

Operationally, three gates:

1. **Classify every finding at intake as PIXEL or FIELD, and never let a FIELD bug be closed by a PIXEL fix.** #07 hid the ghost on two pages and left `n_paper_books: 17` in the API and `"17 paper books"` on Pulse — that's a FIELD bug closed by two PIXEL fixes, and it *created* a P3 contradiction. #01 is the same shape one severity up.

2. **A panel that makes a truth claim ships behind a verified predicate, or it doesn't ship.** `LIVE NAV · REAL CAPITAL` should have been blocked on `positions/reconcilers/alpaca.py:48` deriving `account` from `AlpacaClient.is_paper` (a ~3-line change: `f"{'paper' if client.is_paper else 'live'}:equities-alpaca"`, after which `nav.py:142`'s `startswith("live:")` filter does the right thing for free and the topbar's blend becomes *legible* rather than *false*). Shipping the label first inverted the risk. **The label is a promise the ledger has to keep.**

3. **Fix the oracle before the next wave, and treat it as a Wave-4 blocker.** `dashboard_visual_audit.py`'s settle predicate (`:598 t.length > 100`), its hardcoded `timeout=2000` that ignores `--settle-ms` (`:609`), and its swallowed exception (`:610`) mean Wave 4 will ship into an environment that cannot tell a working page from a skeleton. 13 of 23 pages have no DOM assertions in `configs/dashboard_visual_assertions.yml`. **You cannot ship a data-honesty wave on an oracle that a skeleton defeats** — you'd have no way to know whether the fix took.

**Concretely for Wave 4:** the 7 stragglers are `models, audit, risk-lens, alpha-health, paper-soak, synthesis, settings` — and that set contains the two pages that carry the *entire* measurement story (`paper-soak`, `alpha-health`). Reskinning them will make their contradictions (weather FAIL-vs-PASS on the same 609 rows; `alpha-health`'s green ADR-002 pass badge on a domain with no Rank IC) **more legible and more believed**, exactly as the honesty band was. Do the field fixes on those two pages *first*, then reskin. That is the one place where sequencing data-before-UI is not a preference but a requirement.

---

## 6 · What I could not determine

- **The `$327` figure in #03.** I could not locate its derivation in the repo or the payloads and declined to reconstruct it. `4 × $81.75 = $327.00` fits the clone-book shape and the 6-day-old snapshot, but that is a guess and I'm not grading on it. The mechanism grade in §2.3 stands independently.
- **Whether `live`'s measurement pill is genuinely broken.** `pages/live.html:81` declares `<span id="live-measurement-pill">`; the id **is** in the captured prod DOM; `render/live.txt` contains **zero** occurrences of "measurement"; and `loadMeasurementHealth()` is called on *both* the primary (`:174`) and fallback (`:189`) boot paths, and its fail-soft branch (`:439-443`) always writes at least `measurement: —`. The capture's console shows `live composite fetch failed, falling back to individual loads: TypeError: Failed to fetch`. So: either a real bug, or an artifact of a capture that aborted in flight. **The frozen evidence cannot distinguish these** — which is itself the finding. The team's own liveness oracle cannot answer *"did quick-win #02 ship on the Live page?"*, and that is a direct consequence of quick-win #06. If you fix one thing before Wave 4, fix that.
- **`#01`'s and `#04`'s grades** are the controller's, carried forward, not independently re-derived. §3 extends #01 with the topbar; I did not re-open #04.