I have enough evidence. Writing the synthesis.

---

# Systemic patterns across the Sibyl ops dashboard
**Cross-cutting critic pass · 23 pages · 212 panels · follow-up to the 2026-07-10 audit**

Seven root causes account for **~62 of the 100 verified survivors** and most of the 39 unverified. They are ranked below by (pages affected × severity). The per-page agents each found a symptom; none could see that four of these live in *shared* code or in a *backend field convention*, and that fixing one location retires a dozen findings.

The single most important structural fact I found: **the prior audit's headline fix shipped as a panel on one page, while the thing it was meant to correct still renders in the persistent chrome of all 23.**

---

## RC-1 — "live" means five different things, and the flagship number is 97.6% simulated
**23 pages · P0 · the root cause of ~11 survivors**

The controller established that `reconcilers/alpaca.py:48` hardcodes `account: str = "live:equities-alpaca"` and `positions/nav.py:142` folds every `live:*` into `live_cash`. That is correct but understates the blast radius. The deeper defect is that **there is no predicate anywhere in the system for "is this real money?"** — so every consumer invented its own, and the word "live" now carries five unrelated meanings *on the same screen*:

| Rendering | Location | What "live" actually means |
|---|---|---|
| Topbar `● LIVE` (green dot) | `index.html:70` + `portal.js:674` `txt.textContent = live ? "live" : "offline"` | **the websocket is connected** |
| `live:` account prefix | `positions/nav.py:142` `if not b.account.startswith("live:")` | **a broker client is configured** |
| "LIVE NAV · REAL CAPITAL" | `pulse.html:210` | **real capital** (the only honest use) |
| PRODUCTION "live in trader" | `models.html:113` `delta: "live in trader"` | **registry status == production** |
| Options proxy "Mode: **live**" | `markets.html:514` `opt.proxy_mode === "live" ? "warn"` | **`--no-dry-run`, against paper Alpaca** |

Derived from `api/portfolio__nav.json` (`breakdown.live_cash` = `{"live:kalshi": 0, "live:equities-alpaca": 9972877}`; `breakdown.live_value` = `{"live:equities-alpaca": 7129924, "live:public": 2374572}`):

```
total_nav                        $980,738.18   <- topbar "NAV $980.7k", all 23 pages
  paper books                    $785,964.45   (80.1%)
  Alpaca PAPER, labelled "live:" $171,028.01   (17.4%)
  ---- actually real capital ---- $23,745.72   ( 2.4%)
```

**Real capital on this platform is $23,745.72 — one Public.com equity position. Kalshi is $0.00.** The pulse honesty band's "LIVE NAV · REAL CAPITAL $194.8k" overstates real money by **8.2×**. Quick-win #01 isn't half-done; it shipped a *frame* around a number that was never audited.

**Fix (one place, not eleven):** the `live:` prefix is a *label*, and labels are the wrong type for this. Derive account realness from `AlpacaClient.is_paper` / `AlpacaAuth.paper` at reconciler-construction time and introduce a third tier — `paper:` / `broker-paper:` / `live:` — so `nav.py:142`'s prefix test keeps working and every downstream consumer (pulse, live, positions, risk, futures, models, strategies) inherits the correction for free. Then ban the bare word "live" from UI copy: the topbar dot becomes `● CONNECTED`, models becomes "registry: production (paper-routed)", markets becomes "Mode: no-dry-run → paper endpoint".

---

## RC-2 — The topbar defeats the honesty band on 23/23 pages, using a split the backend already computed
**23 pages · P0 · highest leverage fix in the entire review**

`portal.js:160-171` renders `total_nav_cents` and `day_pnl_cents` into `#topbar-nav` / `#topbar-day-pnl`. This is in the app shell, so it is on **every page**. The rendered text is byte-identical across all 23 captures:

> `SIBYL / NAV / $980.7k / DAY P&L / +$9.7k` — verified in `render/pulse.txt`, `live.txt`, `risk.txt`, `models.txt`, `markets.txt`, `settings.txt`

Look at `render/pulse.png`. The band at `pulse.html:204-214` renders **"2 · HONEST MONEY — demoted below skill · split, never blended"**, ghosts the paper tile with a hatched fill, and anchors on a cyan "$0 · LIVE-CONFIRMED ALPHA P&L". Eighteen pixels above it, in brighter chrome, the topbar renders `$980.7k` blended with no marker at all — plus a green `● LIVE`. The band is *below the fold's own contradiction*.

The infuriating part: **the backend already did the work and the frontend throws it away.** `api/portfolio__nav.json` ships:

```json
"day_pnl_cents": 968785, "day_pnl_source": "total", "paper_day_pnl_cents": 13851, "curve_source": "history"
```

The route explicitly labels its own number `"total"` and hands you the paper/live split. `day_pnl_source`, `paper_day_pnl_cents` and `curve_source` appear **nowhere in `pages/*.html` or `js/*.js`**. The `+$9.7k` flashing green on every page is $9,687.85, of which $138.51 is the paper books and ~$9,549 is the Alpaca paper account.

**Fix:** the topbar is 3 lines of `portal.js`. Render `NAV $786.0k sim · $23.7k real` and gate the Day P&L cell on `day_pnl_source`. This retires the pulse P0, the live P0, and the "never blended" credibility problem across the whole surface in one edit. Do this *before* Wave 4.

---

## RC-3 — Zero is both an unmeasured sentinel and a measured value; null-guards miss it; the sign predicate paints it green
**8 pages · P1 · a three-link chain, and every link is separately wrong**

This is the pattern the per-page agents kept re-discovering under different names ("false green", "fabricated zero", "falsy-zero"). It is one chain.

**Link 1 — the backend has no sentinel convention.** I scanned all 63 payloads for single records that mix a `null` sentinel and a `0` sentinel. **12 endpoints do it.** The clearest, from `api/festina__details.json`:

```json
{"run_id": 93, "rank_ic": null, "hit_rate": null, "n_tickers": 0, "mean_excess": 0.0}
```

Four fields, one record, two conventions for "we did not measure this." Same file, `source_stats`: `{"mean_ic": null, "std_ic": null, "ic_ir": 0.0}` — an information ratio of 0.0 whose numerator is `null`. And `api/promotion-candidates.json`:

```json
{"dsr": null, "pbo": 0.0, "overfit_pass": true, "overfit_reason": "PBO 0.000 (informational, not gating); DSR inputs unavailable; skipped"}
```

`pbo: 0.0` does not mean "0% probability of overfit" — it means *nothing ran*. It is the best possible score, emitted for a gate that never executed. Worse, `rolling-ic.json` for equities emits `"below_trigger_now": false` with `"n_points": 0` — the backend itself synthesises an **affirmative pass** for a domain with zero observations, and parks the truth in a prose sibling (`maturity_note`) that RC-2 then drops.

**Link 2 — every frontend guard checks `!= null`, so `0.0` sails through.** `festina.html:637` is *correctly* written: `r.mean_excess != null ? ... : "—"`. It is defeated by Link 1. Meanwhile `|| 0` coercion appears **145 times across 20 pages** (paper-trading 21, live 18, risk 16). `risk.html:230` — `worst_dd_pct != null ? ... : 0` — turns an unmeasured drawdown into a green "below 10%".

**Link 3 — half the sign predicates paint exact-zero green.** The codebase contains both idioms:

- `>= 0 ? "pnl-up" : "pnl-down"` — **zero → GREEN**: `festina.html:202,441,637,806,975`, `positions.html:327,385`, `live.html:315`, `strategies.html:169`
- `> 0 ? up : < 0 ? down : muted` — **zero → muted, correct**: `risk.html:413`, `sports.html:1439`, `paper-trading.html:93`, `recommendations.html:156`, `strategies.html:137`

`strategies.html` uses **both**, 32 lines apart. `risk-lens.html:139` is the worst variant — `r.period < 0 ? "neg" : "pos"` — no null branch at all, so a completely empty book paints nine consecutive gains.

**Verified end-to-end**, `render/alpha-health.txt:116`:
> `weather	—	above 0.08`

A green ADR-002 **pass** badge, next to an em-dash Rank IC, for a domain that has no Rank IC. Chain: payload `weather.below_trigger_now = null` → `alpha-health.html:393` `if (d.below_trigger_now)` → falsy → else → `badge good "above 0.08"`. Compounded by a second bug on the same line — `alpha-health.html:384`'s lower-is-better exclusion tests `isRps`, and weather's `"metric": "crps"` ≠ `"rps"`, so weather never reaches its own honest branch.

**Fix:** this is a *contract* fix, not 10 UI fixes. Pick one sentinel — `null` — and make the scoreboard/festina/promotion writers emit `null`, never `0`/`false`, for unmeasured. Add a lint (the repo already has `just audit-wiring` precedent) forbidding `>= 0 ? pnl-up` and bare `|| 0` on any `*_cents`/`*_ic`/`*_rate` field. Note this is the **5th sentinel-vs-comparison instance** in this codebase — ADR-025 §4 logged the 4th (`NaN > bound`). It is now a recurring architectural failure, not a bug.

---

## RC-4 — No shared status-pill primitive → vocabulary drift → severity inversion
**9 pages at risk, 2 actively broken · P1**

There is no `pill()` in `portal.js`. **Nine pages redeclare their own** (`cicd, festina, futures, live, positions, promotion, risk, sports, tomorrow`), each with a private status vocabulary, each concatenated straight into a class: `el("span", { cls: "pu-pill " + status })`.

The CSS vocabulary is fixed and small — `portal.css:961-966` defines exactly `.pu-pill.{ok,warn,accruing,fail,mute,confirmed}`. `cicd.html:232` documents its contract (`Status ∈ ok|warn|accruing|fail|mute`) and honours it. `risk.html:189` declares a *different* one (`"ok"|"warn"|"breach"`) and **`.pu-pill.breach` does not exist**.

The result is a **severity inversion**, visible in `render/risk.png`. `risk.html:271` translates for the hero (`verdict.status === "breach" ? "fail"`) but `risk.html:284` passes `ck.status` raw. So:

- `Conc. 1.0% · below 20%` → status `ok` → **crisp cyan pill** (benign)
- `Max DD 39.91% · above 10%` → `risk.html:231` `worst > 10 ? "breach"` → `pu-pill breach` → **no CSS, unstyled plain text**

The single most severe check on the page — the one *driving* the hero's "BREACH — envelope exceeded" — renders less prominently than the check that says everything is fine. Same class of defect on `paper-soak.html:68-69`, which emits `.bar-wrap` / `.bar-fill` / `.bar-good|warn|bad`: **zero occurrences in `css/portal.css` or `css/components/`**. `render/paper-soak.txt:77-81` shows the consequence — `66 / 28` and `0 / 100` as bare text. The ADR-004 promotion clock's bars *and their entire colour signal* are invisible.

**Fix:** promote `pill(status, text, title)` into `portal.js` with cicd's documented vocabulary, have it `console.warn` on an unknown token, delete the nine local copies, and add a CI check that every `pu-pill <token>` emitted in `pages/` has a matching CSS rule. That check would also have caught `bar-wrap`.

---

## RC-5 — Presence-as-liveness: existence and recency are being used as proof of correctness
**7 pages · P1 · and the #04 overcorrection is the archetype**

The controller nailed the archetype. `positions.html:289` is `Math.max(...reconTimes)` — the **newest** row. The comment at `positions.html:276` even names the history: *"#1255 / spec §6 fix: per-row 'reconciled 850h ago' was rendering red."* A false alarm (oldest row) was fixed by inverting to a false all-clear (newest row), while 44/75 rows ($57,292) go broker-uncompared for up to 41 days and print drift `0`. **Neither bound is a freshness measure; a set's age is not one number.**

The same substitution recurs: `futures` derives "TSMOM live" from *file existence*, no timestamp; `strategies` derives "ALL ARMED" from *absence of a halt flag on disk*; `risk-lens` renders a 6-day-stale IPC artifact as `status: "ok"`; `paper-trading` fetches the tournament's `stale_seconds`/`halted` and discards both (an RC-2 instance).

The enabling condition: `portal.js:1347` provides `fmtAge()` — a **formatter** — but there is no shared *policy*: no "is this stale?" predicate, no standard age chip. So each page decides, and four decide not to: **`audit.html`, `promotion.html`, `strategies.html` and `synthesis.html` contain zero freshness tokens** (`fmtAge|age_s|_ts|stale|fresh|as of|updated` = 0 matches). Four pages render no freshness signal whatsoever.

**Fix:** one shared `W.Freshness.chip(ts, {cadence})` returning fresh/warn/stale under the existing `STALE_GRACE_FACTOR = 1.5` law, mandatory on any panel whose data has a timestamp. For positions specifically, the hero must report the **distribution** (`31/75 fresh · 44 rows 1-41d uncompared`), never a scalar — and until the reconcile heartbeat is the source, it must not say "CLEAN".

---

## RC-6 — The cap is the window: row limits silently redefine the time range in the title
**7 pages · P1/P2**

Every page that labels a window computes it from a **row cap**, then labels it in **time**. The cap always binds first, so the label is always a lie in the safe direction (understating badness):

- `cicd` — `gh run list --limit 100` labelled "24h"; on this autonomous-dev repo that is **69 minutes**. `render/cicd.txt:97` prints "6 workflows · last 100 runs" — the honest denominator is *right there*, and the panel headline still says 24h.
- `synthesis` — `portal_routes.py:8967` `LessonsStore().list_recent(days=7, limit=500)` and a `limit=1000` cap that is **saturated**, so every "Count (14d)" is a truncated floor over an unknown shorter window.
- `chatops` — `portal_routes.py:8906` `list_recent(kind=None, limit=500)`; "EXPIRED UNACTIONED = 20" has no window — it is whatever 500 rows happen to span (currently ~22 days), presented beside a live "STUCK >5M".
- `risk` — every panel labelled "30d"; a 10,000-row ring buffer truncates 8 of 16 books to **7-11 days**. The hero's BREACH is driven by an 11-day book.
- `audit` — the select option reads literally "all events" while building `exclude_event_type=MARKET_SNAPSHOT`, hiding **74%** of the trail.
- `tomorrow` — eyebrow says 50 timer fires, table renders 25; "Next 24 hours" shows the next **4.1**.
- `models` — status chips sum to 419 against a total of 422.

**Fix:** any panel with a windowed label must receive `{window_requested, window_actual, truncated: bool}` from its route and render the *actual*. Where the cap binds, say so: "last 100 runs · 69 min". One shared `W.WindowLabel` + a route-side contract.

---

## RC-7 — Composite endpoints ship everything; pages read a field
**8 pages · P2/P3 — the Wave-2 boot-composite refactor's unpriced side effect**

`#1062` fanned per-page boot XHRs into single composites. It cut round-trips and inflated bytes, because nothing prunes:

- `chatops/overview` **809 KB**; ~397 KB is the `recent` stream, of which the page renders ~40 KB — the remaining ~358 KB exists to compute two hero integers that RC-6 shows are mis-windowed anyway.
- `portfolio/nav` **175 KB** — 981 curve points fetched with default `curve=true`, re-fetched every 30 s, by **two** pages (`pulse`, `live`), to draw one 200×40 px sparkline. It is 80% of live's 218 KB.
- `risk/series` **211 KB** for 3,212 points (~66 B/point, mostly redundant ISO-8601 precision).
- `tomorrow` **54.6 KB**, 93% an opportunities array the page reads `.length` from.
- `cicd` **58.9 KB behind 5.35 s** of server-side `gh` shell-out, re-fetched every 30 s.

This is the cheapest cluster to fix (`?curve=false`, `?fields=`, a `limit` the client actually passes) and I rank it last deliberately — **none of it is a truthfulness defect, and truth should be spent first.**

---

## On the prereg tension the mandate asked me to resolve

The 2026-07-10 audit demanded a "paired-vs-control forest plot" and a "Strategy Sleeves panel." `docs/preregistration/2026-08-19-decision-protocol.md` forbids publishing sleeve entries at `n_obs < 30`, and the writer's nulling of `delta`/`bh_significant` below the floor is **correct — do not touch it**.

These are only reconcilable one way: **render the accrual, never the estimate.** Pulse already proves the pattern works — `render/pulse.png` shows `FALSIFICATION BAR · VS 1/N` reading `0 / 11 published · furthest sleeve 5/30 obs · first p-values ~2026-08-19 · not yet load-bearing`. That is a forest plot's *x-axis with no points on it*, and it is more honest than any interim estimate would be. A prereg-legal sleeve panel is a maturity ladder (n/30 per sleeve, days-to-power, which arm) with the effect column rendered as `—` until the floor clears — never a greyed-out number, because RC-3 teaches that a rendered number is read as a measurement regardless of its styling.

Note the live contradiction this creates and **do not paper over it**: pulse's own `SLEEVE KILL BOARD` renders **"2 kills"** in `--breach` red — an observe-only, operator-gated artifact (ADR-023 §3-D4) painted with the colour reserved for system breach, on the same screen that correctly refuses to publish the p-values those kills would rest on. That is a colour-law violation *and* a prereg-spirit violation. Kills are `--accrue` amber at most.

---

## Colour law: red is being spent on non-breaches, and it is now systemic

The law is "red = BREACH ONLY." Counting actual reds on the captured surface, red currently means *seven* things, and **the flagship page violates it twice in one screenshot** (`render/pulse.png`): `measurement: FAIL` red — annotated *by the page itself* "plumbing trust, not a trading breach" — and `2 kills` red. Elsewhere: `tomorrow` paints a stagnation score red while its halts panel is empty; `prs` paints full-red BREACH for a conflicting dependabot bump; `cicd` counts `cancelled` runs as failures and paints them red, contradicting its own hero ("fails 0"); `risk-lens` paints the Student-t row red whenever the fit merely *succeeded* (ν=17.3 is benign).

**On this dashboard today, red is negatively correlated with severity** — the one genuine breach candidate (`Max DD 39.91%`) renders as unstyled grey text (RC-4). Red has stopped being information.

---

## Recommended order

1. **RC-2 topbar** — 3 lines, 23 pages, retires two P0s. Do it first; it is the highest truth-per-byte edit available.
2. **RC-1 account tier** — one type change in the reconciler + `nav.py`; corrects the money on 7 pages. Ships the *substance* of quick-win #01 that Wave 0-3 only framed.
3. **RC-3 sentinel contract** — backend-first (`null`, never `0`), then the lint. This is the 5th instance of this class; treat it as an ADR, not a patch.
4. **RC-5 positions hero** — currently a false ALL-CLEAR on money reconciliation. Strictly more dangerous than the false alarm it replaced, and it is *shipped*.
5. **RC-4 shared pill + CSS-existence CI check** — cheap, and it un-inverts severity.
6. **RC-6 window contract**, then **RC-7 payloads**.

Wave 4's 7 unmigrated slugs (`models, audit, risk-lens, alpha-health, paper-soak, synthesis, settings`) are **not the priority** — they are conspicuously over-represented in RC-3/RC-5/RC-6 (unmigrated pages have no freshness discipline and the weakest sentinel handling), so fixing the root causes first means Wave 4 inherits correctness rather than re-porting bugs into Pulse styling. **Migrating them first would launder these defects behind a design system that reads as trustworthy.**

---

## What I could not determine

- **The residual ~40% bracket incoherence.** The controller's dedup (639 coherent / 593 incoherent, mean Σp 1.4171) removes the (event × model) confound from the "554/1232" headline but not the residual. I confirmed `measurement-health.json` ships `bracket_coherence` and `signal_settle_skips` and that **neither string appears anywhere in the frontend** — so this alarm is invisible to every operator regardless. Whether the residual is a real record-path defect or a second confound needs a PG query I cannot run from frozen evidence.
- **Whether `ic_ir: 0.32355` (options_flow) is meaningful** given `mean_ic: null` in the same record. The IR is clearly not derived from the null `mean_ic`, so it comes from a different code path — I could not determine which, or whether the number is trustworthy. It is currently rendered.
- **Per-page render fidelity.** `scripts/dashboard_visual_audit.py`'s settle predicate is unreliable (established). `paper-trading.txt` was re-captured; I did **not** re-verify the other 21 captures against the ~2.25 s threshold, so any finding resting on a *blank/loading* panel (rather than on source or payload) should be treated as unconfirmed. Every claim above rests on source, on an API payload, or on a literal quote from a `.txt`/`.png` I read directly — deliberately, for this reason.
- **`futures` file-existence liveness** — I confirmed the symptom from the merged findings and from `futures.html` having only 3 freshness tokens, but my grep for the route-side existence check returned nothing, so I could not cite the server line. Inherited, not independently verified.