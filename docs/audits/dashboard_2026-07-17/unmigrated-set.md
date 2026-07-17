I have what I need. Writing up.

---

# The Unmigrated Set — Wave 4 as a system

**Scope:** `models`, `audit`, `risk-lens`, `alpha-health`, `paper-soak`, `synthesis`, `settings`. Source pinned at `9d021b84` in `/Users/dro/rice/sibyl-dashreview`. Every claim below is cited to source line, rendered DOM, screenshot, or captured payload.

---

## 1. The headline: the split-brain is not two design languages. It's one stylesheet and two meanings.

The premise of my mandate — "two design languages live at once" — turns out to be **false, and the truth is worse**.

There is exactly one stylesheet. `portal.css:43-47` re-pointed the legacy color names to Pulse hues *on purpose*:

```
/* Legacy names re-pointed to Pulse hues (spec §2.1: names survive the
   migration so unmigrated pages keep resolving; removed in the final
   cleanup PR). --green now = the reserved/confirmed green.  */
--green: #2BD97C;   --red: #E5534B;   --amber: #E8A33D;   --blue: #3DD9C6;
```

The comment says the names "survive the migration." What actually survived is the *name*. The **meaning inverted underneath it**. The unmigrated pages did not keep legacy semantics — they involuntarily adopted Pulse's hues while keeping legacy intent. That is strictly worse than either consistent state, because a page that looked wrong would get fixed; a page that looks *right* and means something else does not.

Concretely, `--blue` — which every pre-Pulse page reaches for to mean "informational, neutral" — is now byte-identical to `--live` (`#3DD9C6`), the token Pulse reserves for **healthy/live/confirmed**. And `--green` is now `#2BD97C`, which `portal.css:27-29` declares:

```
green = RESERVED (live-confirmed money / passed gates)
```

### The census (rendered DOM, `evidence/render/*.html`)

| page | reserved-green elements | what they actually are |
|---|---|---|
| `settings` | **17** × `pill armed` (`portal.css:737` → `var(--green)`) | 17 **paper** strategies: `paper_crypto`, `paper_equities_*`, `festina`, `put_write` |
| `models` | **14** × `pill production` (`portal.css:732` → `var(--green)`) | registry *labels* on a surface CLAUDE.md calls "99% paper" |
| `risk-lens` | **9** × `class="pos"` (`portal.css:476` → `--pnl-up` #2BD97C) | nine `+$0.00` |

**40 elements painted in the "live-confirmed money" green across a set of pages where no element represents live-confirmed money.** Meanwhile `pulse.html` went to real trouble to avoid exactly this — its `LIVE-CONFIRMED ALPHA P&L` tile prints `$0` and captions it *"$0 by construction (ADR-021) — no model has passed the live-validation gate. The load-bearing number, shown big because the honesty is in showing it."*

`settings.png` is the sharpest artifact: a column of 17 green `ARMED` pills beside a column of **17 red `halt` buttons**. Under Pulse law red = BREACH ONLY. That's the densest concentration of breach-red in the entire portal, and none of it is a breach — they're routine action buttons.

### The token that means two colors

`portal.css:453-458` documents its own contract:

```
 * Usage: <span class="badge good">OK</span>     → green chip
 *        <span class="good">+3</span>           → green text, no chip
```

Fifteen lines later:

```
portal.css:469  .badge.good { background: rgba(61, 217, 198, 0.12); color: var(--live); }   /* CYAN  */
portal.css:476  .good { color: var(--pnl-up); }                                              /* GREEN */
```

`badge good` is cyan. `good` is green. The doc comment two lines above says both are green. **The migration re-pointed the chip and left the bare helper, and never touched the comment.** Anyone reading the contract and writing new pre-Pulse code will get the wrong hue, silently. This is live in `paper-soak.html` right now: line 53 uses `badge good` (cyan) and line 67 uses bare `good` (green) — same file, same author, two hues, one token.

**Cost, stated plainly:** the split-brain costs ~zero in *aesthetics* (the pages look fine, they share a stylesheet) and everything in *semantics*. The Pulse redesign's central deliverable was the color law — cyan/amber/red/green mean specific things. The unmigrated set is 40 counterexamples that quietly falsify the law on the pages an operator visits to check models and to halt a strategy.

---

## 2. `models` is the one unmigrated page that doesn't admit it's unmigrated — and it's the one where it matters most

`portal.js:333-345` appends a `pre-pulse` chip to `#page-root .page-title` for any slug not in `PULSE_MIGRATED`, with `title="This page has not been migrated to the Pulse design system yet — legacy color semantics apply."`

Then `models.html:148` runs:

```js
titleEl.textContent = `Models · ${total} registered · production / shadow / experimental / deprecated`;
```

`textContent =` wipes every child node — **including the chip portal.js appended moments earlier during `navigate()`**. Verified in the frozen render:

| page | `pre-pulse-chip` in rendered DOM |
|---|---|
| audit, risk-lens, alpha-health, paper-soak, synthesis, settings | 1 |
| **models** | **0** |

`models.png` confirms: the title bar reads `Models · 422 registered · …` with no chip. `models.html:146` is the **only** `.page-title` textContent rewrite in the entire `pages/` directory (`grep` returns one hit).

So: the page carrying 14 of the 40 reserved-green violations, sitting at nav slot 4 (`g m`), is the single page that drops the "legacy color semantics apply" disclaimer. And it does it by accident, via a one-line title cosmetic written before the chip existed.

---

## 3. The decision hazard: `paper-soak` and `promotion` contradict each other on the one action reserved for the human

This is the finding I'd act on first, and no per-page agent could see it.

**`paper-soak` (pre-pulse, `g p`)** — `evidence/render/paper-soak.txt`:
> `Paper-Soak Progress · 1 promotion-ready · 7 in soak · 6 waiting`
> `crypto | READY_FOR_APPROVAL | 66 / 28 | 919 / 100 | reconciled | pending | approval: pending operator /promote_from_shadow`

**`promotion` (PULSE_MIGRATED, `g g`)** — `evidence/render/promotion.txt`, same capture window:
> `NONE ADVISE-READY · 1 blocked · 1 hold · 2 total`
> `crypto_20260704_1900 v? · crypto` → **`BLOCK`**
> `live evidence blocks: FAIL (superiority): delta_ci_low=+0.0000 <= margin +0.0050 (n=67 >= superiority_n=26)`

Same shadow model. Same day. Two nav slots apart. One page says the live evidence **blocks**; the other says every gate is green and the **only** remaining blocker is your signature.

The root cause is in the source, and it's structural. `src/sibyl/monitoring/paper_soak.py:104-145` computes the verdict from **counting**:

```python
if days_elapsed is None or days_elapsed < SOAK_DAYS_TARGET: ...
if settlement_events < SOAK_EVENTS_TARGET: ...
if reconciliation == "stale": ...
```

`grep -n "live_confirmation|live_gate|pre_regist|superiority|paired" src/sibyl/monitoring/paper_soak.py` → **zero hits.** The module has no idea the live-confirmation gate exists.

This is exactly the shape my mandate suspected. `paper_soak.py` encodes ADR-004 §7 (2026-05-09): clock, event count, reconciliation, approval. The gate that supersedes it — ADR-025 pre-registration + paired superiority, wired into `live_confirmation`'s **mandatory** gate at #1205 and BOUND `mandatory` since 2026-06-30 per CLAUDE.md — landed *after* paper-soak was built. **paper-soak is a pre-measurement-era page that never learned the measurement shipped.** It says `READY` because it counts events; it does not measure skill.

`919 / 100` is not evidence of anything. It's throughput. Pulse says this correctly one page over: *"the loop is flowing (throughput, not alpha)."*

Aggravating detail: paper-soak's own explainer links to `/portal/alpha-health` (`paper-soak.txt` line 1), **not** to `/portal/promotion`. The page that would correct it is the one page it doesn't link.

---

## 4. `alpha-health` has been ~80% superseded by the page that shipped after it

Side-by-side, `alpha-health.png` vs `pulse.png`:

| alpha-health panel | pulse equivalent | verdict |
|---|---|---|
| `PER-DOMAIN STATUS · VS ADR-002 TRIGGER` — 8 rows, source `/api/portal/rolling-ic`, renders `equities — no_data`, `nfl — wired · awaiting data` | §1 `FLYWHEEL SKILL` — same 8 domains, **same endpoint**, with sparklines, `MATURING`/`TRACKING`/`ACCRUING 18/30`/`NO WRITER` states, and honest qualifiers (`94 incompl.`, `251 prior-era point(s) withheld`) | **pulse strictly dominates** |
| `ROLLING RANK IC · 12 MONTHS` chart | per-domain sparkline per tile | pulse wins (alpha-health's chart is a survivor P1: *"titled '12 months', plots 14 hours of one day"*) |
| `DISCOVERY FUNNEL · 7D` (12→25→1→0→0, `/api/portal/alpha-funnel`) | `CRYPTO RESEARCH FUNNEL` (3.89M→541K→5, `/api/portal/crypto-flywheel`) | **different data — genuinely unique to alpha-health** |
| `PER-DOMAIN STAGNATION SCORECARD` | — | **unique** |

alpha-health's unique surface is two panels. Its other three are a worse rendering of Pulse §1's data. And the duplication actively misleads: alpha-health prints crypto as `0.007 RPS↓` with no qualifier, while Pulse prints `RPS 0.007 / 94 incompl. / 251 prior-era point(s) withheld` from the same route. **Two pages, one endpoint, two honesty levels.**

Worse, they now disagree with a *third* surface. `/api/portal/crypto-flywheel` (captured) reports five v17 challengers at `ic: 0.8057, 0.8056, 0.8055, 0.8055, 0.8047` — an IC of 0.80 across five different architectures agreeing to the third decimal is a degenerate-computation tell, not alpha. alpha-health's crypto row shows none of it. Pulse's own P1 survivor confirms the honesty caveat meant to catch this is dead code (1e-9 tolerance vs 4th-decimal spread).

---

## 5. Two silent-rot findings in the supporting tooling

**(a) `paper-soak`'s progress bars have never existed.** `paper-soak.html:71-74` emits:

```html
<div class="bar-wrap" title="…"><div class="bar-fill bar-${cls}" style="width:${pct}%"></div>
  <span class="bar-label">${num} / ${tgt}</span></div>
```

`grep -rn "bar-wrap|bar-fill|\.bar-good|\.bar-warn|\.bar-bad|bar-label" css/` → **zero matches across every stylesheet.** The rendered DOM carries 15 of them (`9 bar-bad`, `5 bar-good`, `1 bar-warn`). They render as unstyled block divs — which is why `paper-soak.txt` shows `66 / 28` orphaned on its own line, and why `paper-soak.png` shows plain text where the ADR-004 gate progress bars should be. The page's primary visual affordance, the thing that makes `919 / 100` scannable, is dead markup. `paper-soak.html` is the only file that uses these classes, so nothing else broke when they were dropped — nobody noticed for however long.

**(b) `synthesis` has zero DOM assertions, and the audit over-reports coverage.** `configs/dashboard_visual_assertions.yml:114-117`:

```yaml
  architect:
    - selector: "[id=page-root]"
      min_chars: 100
      label: "synthesis page rendered (≥100 chars visible)"
```

The **label** was updated for the `architect`→`synthesis` rename (#1062/#1068). The **key** was not. `scripts/dashboard_visual_audit.py:1109` does `assertions_by_page.get(name)` where `name` is a filesystem stem from `_PORTAL_PAGES_DIR.glob("*.html")` (line 116). There is no `architect.html`. So:
- the `architect` assertion **never runs**,
- `synthesis` gets `.get("synthesis")` → `None` → **no assertions**,
- and line 1037 prints `f"({len(assertions_by_page)} pages covered)"` = **10**, when 9 pages are actually covered.

The config's own header warns: *"declaring a check on an unshipped page guarantees a failure on every audit run, which is noise."* The failure mode is the **inverse and worse**: a check on a *renamed* page silently stops running forever. CLAUDE.md already carries the lesson ("Renaming a page slug means updating file-stem tooling too — the hourly `dashboard_visual_audit.py` globs page file stems"). It was half-learned: the glob was made auto-discovering; the assertions key was not.

Of the 7 unmigrated pages, `models`/`audit`/`settings` have assertions; **`risk-lens`, `alpha-health`, `paper-soak`, `synthesis` have none.** The three pages that carry the measurement story have zero DOM assertions, on top of the ~2.25s settle bug the controller established.

**Evidence-integrity caveat, since I was asked to look at screenshots:** `audit.png` and `audit.txt` **disagree** — the PNG shows all six strip tiles as skeleton shimmer with `loading…`, the TXT shows them filled (`EVENTS 574854`, `EVENT KINDS 7`, `OVERRIDES 3`). Same capture run. That's the 2.25s artifact firing inside my own frozen evidence. I did not rely on either for a color or count claim about that strip.

---

## 6. `/api/portal/pnl/by-sleeve` is the last zero-consumer surface — and should be deleted, not surfaced

Grading the 2026-07-10 audit's headline claim, which was *"4 of 6 measurement surfaces had ZERO frontend consumers; the word 'sleeve' appeared 0 times in the frontend."*

**Mostly delivered.** `grep -rl` across `pages/` + `js/`:

| surface | consumer at 9d021b84 |
|---|---|
| `/crypto-flywheel` | `pulse.html:157` ✅ |
| `/kill-recommendations` | `pulse.html:163-173` ✅ |
| `/paired-vs-control` | `pulse.html:189-192` ✅ |
| `/rolling-ic` | `pulse.html`, `alpha-health.html` ✅ |
| `/measurement-health` | `pulse.html`, `paper-soak.html`, `live.html` ✅ |
| **`/pnl/by-sleeve`** | **none** ❌ |

"sleeve" now appears 4 times in the frontend, all in `pulse.html`. And crucially — **the prereg tension the audit created was resolved correctly.** `pulse.html:189` renders:

> `FALSIFICATION BAR · VS 1/N` — `0 / 11 published` — *"furthest sleeve 5/30 obs · first p-values ~2026-08-19 · not yet load-bearing"*

That is accrual + maturity with **no interim estimate**, exactly what `docs/preregistration/2026-08-19-decision-protocol.md` permits. The 2026-07-10 audit asked for a forest plot; what shipped is a maturity bar. **The right call was made.** Do not revisit it. (`paired-vs-control.json` confirms the writer is nulling correctly: every arm `n_obs: 5, published: false, q_value: null, bh_significant: null`.)

The remaining hole is `pnl/by-sleeve`, and the fix is **not** to build a consumer. Its captured payload:

```json
{"status":"not_tracked","detail":"No PnL attribution artifact yet (expected at data/pnl_attribution.json). Tag trades via PnLAttributor.attribute_trade(..., sleeve=...) and persist with .save() to enable this widget.","sleeves":{}}
```

Its backing artifact was never produced, and its job — per-strategy sleeve NAV — was superseded by `trading/sleeves/` (#1199/#1201) feeding `model_performance_series`, which is what Pulse's kill board and falsification bar already read. **Delete the route and its `portal_openapi.yaml` entry.** It's a stub that has been advertising a widget that will never be built.

---

## 7. Per-page verdicts

### `models` → **MIGRATE. Keep.**
Irreplaceable: 422 rows, search, 5-way status filter, per-model gate evidence. Nothing else in the portal does registry browsing, and `⌘K` depends on its data (`portal.js:1239`). **Do first:** delete the `models.html:148` title rewrite (fold the count into a subtitle span so the chip survives), and re-point `.pill.production`/`.pill.armed`/`.pill.approved` off `--green`. Registry `production` is a *label*, not a passed gate; ADR-021 says so, and CLAUDE.md says so ("registry-`production` = the model `@production` resolves for paper trading, **NOT a live-validation claim**"). The pill should be neutral/ink, with the live-verdict green earned only from `promotion-candidates`.

### `audit` → **KEEP. Migrate-lite. Move to OPERATE.**
The append-only compliance trail query UI. Compliance-shaped, legally-shaped, and the only thing that reads `/api/audit-trail`. It's also the only one of the 7 outside the `/api/portal/*` namespace. It does not belong under MONITOR next to Models/Markets — it's a forensic tool, not a monitor. It needs a design pass (four P2/P3 survivors) but not a Pulse hero: it has no verdict to state, and forcing one on it would be cargo-culting. **Cheapest real win:** the `all events` option that silently sets `exclude_event_type=MARKET_SNAPSHOT` (survivor P2) — relabel it, don't change the behavior; the behavior is right.

### `risk-lens` → **MERGE into `risk`. Delete the page.**
Three panels: a nine-`+$0.00` P&L attribution hero from a 6-day-stale IPC artifact (survivor P1), a t-copula stress table explicitly captioned *"Observability only — does not gate trading"*, and a 7-row drift-arming table. `risk-lens.png` is **half empty black below the fold**. The whole page is one 1,818-byte, 12ms composite (`/api/portal/risk-lens`) — folding it into `risk` (which already fans `/api/risk-report` + `/api/portal/risk/series`) costs one fetch. There is no argument for a top-level nav slot (`g v`) and a second "Risk" entry in MONITOR. The 2026-07-10 audit said merge it into Risk; **that was right and nothing since changes it.**

### `alpha-health` → **SPLIT, then delete the shell.**
- `PER-DOMAIN STATUS` + `ROLLING RANK IC` chart → **delete.** Pulse §1 does both better off the same endpoint.
- `DISCOVERY FUNNEL · 7D` + `STAGE-TO-STAGE CONVERSION` (`/api/portal/alpha-funnel`) → **move to Pulse** as a second funnel card beside `CRYPTO RESEARCH FUNNEL`. They're complementary: crypto-flywheel is *throughput*, alpha-funnel is *research conversion*.
- `PER-DOMAIN STAGNATION SCORECARD` → **move to `models`.** It's a per-model staleness/anomaly view keyed on `model_id`+`age`+`features` — the exact columns `models` already has. It answers "is this production model rotting?", which is a registry question, not a flywheel question.
- The ADR-002 trigger explainer → keep with the scorecard.

The 2026-07-10 audit proposed folding alpha-health into a Flywheel cluster. **Half-right, and now stale.** Pulse *became* the Flywheel cluster. There is no cluster to fold into — there's a page that already did the job. Don't build the cluster; delete the redundancy and redistribute the two panels that survive.

### `paper-soak` → **MIGRATE, but only after the verdict is fixed — otherwise DELETE.**
This is the honest one. **As currently specified, paper-soak should not exist**, because its headline verdict is wrong in the dangerous direction and `promotion` already tells the truth.

Two coherent futures:
1. **Delete it.** Move the `MEASUREMENT HEALTH` table + coverage funnel to `promotion` (they're the evidence behind its verdict, and `promotion` currently shows the verdict without the plumbing). ADR-004 §7's clock/event counters become four columns on `promotion`'s challenger cards. One page, one verdict, one gate. This is my recommendation.
2. **Rebuild `paper_soak.py::_verdict` to consult `live_confirmation`** so `READY_FOR_APPROVAL` can never contradict `promotion`, then migrate the page.

Option 2 is strictly more work for a page whose remaining value is a table that belongs on `promotion` anyway. **Take option 1.**

Note the mandate's framing was right: paper-soak is exactly the page that should tell the measurement story and predates the measurement build. But the correct response to "this page predates the thing it's about" isn't always to modernize it. Sometimes the modern page already shipped and the old one is just a second, louder, wronger voice.

### `synthesis` → **DELETE the page. Demote to a ChatOps tab.**
`synthesis.txt`: 20 reverse-chronological `auto:weekly_synthesizer` entries, of which **17 say some variant of "flywheel measurement is starved"** — 17 near-identical daily restatements of one standing condition. Plus two count tables (`LESSONS BY KIND`, `LESSONS BY SOURCE`) and a `CADENCE RECOMMENDER` panel that reads *"No cadence-tuner output yet."*

This is a **blog**, not a dashboard. It has no verdict, no threshold, no action. Its one genuinely operational signal — "measurement is starved" — is already the front door: `pulse.png` hero reads `MEASURING · flywheel accruing on schedule · not yet load-bearing`, with `measurement: FAIL` chipped in the hero and re-stated in the ops row as *"plumbing trust, not a trading breach."* Pulse says it once, with a D-34 countdown to the decidable date. Synthesis says it 17 times with no date.

Also telling: 662 `manual` + 521 `auto:pipeline_audit` lessons in 14d completely bury the synthesizer's own 18. The signal-to-noise is structurally bad. The lessons *store* is valuable (`sibyl_lessons` MCP, `playbook_store`); the lessons *page* is not. Fold the feed into ChatOps as a tab, free the `g x` slot and the OPERATE row.

**This is the page that most clearly should not exist.**

### `settings` → **KEEP. Minimal migrate. Do not redesign.**
Correct as-is: API key, font scale, density, RBAC table, 17-strategy halt board. It's a control panel; control panels don't need heroes. Two fixes only:
1. The 17 green `ARMED` pills → neutral. Green here asserts live-confirmed on a paper fleet.
2. The 17 red `halt` buttons → the action color, not `--red`/`--breach`. A button that *causes* a halt is not a breach.

Then it's done. It has an assertion, it loads in ms, it has no data-honesty exposure. **Leave it alone.**

---

## 8. Grading the IA proposal: 23 → 13

Partially delivered, and the remaining arithmetic changed.

- **"kill-recs as an omnipresent inbox drawer"** — *not* delivered as a drawer; delivered as a Pulse card (`pulse.html:163-173`, `SLEEVE KILL BOARD · 2 kills of 10 sleeves · butterfly, gamma_scalp`). **I think the card was the better call** and the drawer should be dropped. `kill_criteria.py` is observe-only and operator-gated (ADR-023 §3-D4); an omnipresent drawer is a nag surface for something with no deadline and no authority.
- **"retire `tomorrow`"** — not done; `tomorrow` is in `PULSE_MIGRATED` (`portal.js:333`) and got Wave-work instead. Out of my scope, but note the audit's own IA said retire and the team migrated it — someone made a call that was never written down.
- **23 → 13**: my verdicts remove **3** (`risk-lens`→risk, `alpha-health`→pulse+models, `synthesis`→chatops) and conditionally a **4th** (`paper-soak`→promotion). That's 23 → **19**, not 13. The rest of the delta was always going to come from the *migrated* set, which is outside my mandate — but the honest read is that Waves 0-3 spent their budget on **redesigning** pages rather than **removing** them, and the unmigrated set is where the removal opportunity concentrated. Wave 4 should be framed as a **deletion wave**, not a migration wave. Four of seven pages want deletion or merge; only `models`, `audit`, and `settings` want work.

---

## What I could not determine

- **Chip color from the screenshots.** `paper-soak.png`'s measurement-health invariant chips read salmon to my eye, but the rendered DOM says `class="badge good"` (6 of 7 on row 1) and `portal.css:469` makes that unambiguously cyan `#3DD9C6` — and `risk-lens.png`'s `armed` chips (same class) clearly *are* cyan. I trust source over eye and have made no claim contingent on the image. Worth a human glance if the exact hue matters.
- **Whether the `.badge.good`→cyan re-point was deliberate.** It's consistent with the Pulse law (a passing invariant *is* "healthy"), but the doc comment two lines up was left asserting green, and `.good` was left green. I can't tell from the diff whether the split was intended or a missed find-replace. It reads as the latter.
- **How long `bar-wrap` has been dead.** I only have the pinned tree, not history. Someone should `git log -S bar-wrap -- src/sibyl/monitoring/static/portal/css/` — if the CSS was never written (vs. deleted), that changes whether this is rot or a never-finished panel.
- **Whether `paper_soak.py`'s `LIVE` verdict is actually read by `festina execute --live`.** The comment at `paper_soak.py:139-141` asserts it is. If true, the module's ignorance of `live_confirmation` is not just a display bug — it's a live-routing interlock that doesn't know about the mandatory gate. I did not trace the call site and **this should be verified before anything else in this report is acted on.** If the comment is accurate, option 1 for paper-soak (delete the page) must keep the module.