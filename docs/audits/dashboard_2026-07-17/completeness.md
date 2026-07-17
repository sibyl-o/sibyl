I have what I need. Writing the report.

---

# Completeness Review — what the 23-page fan-out could not see

I read the merged findings, all 23 `.detail.json` captures, the source at `9d021b84`, and the live API payloads. Five gaps are structural — they are not "one more finding per page," they are holes the per-page method could not have covered. I rank them by what I'd actually fix first.

---

## 1. The verification pass never ran on 7 of 23 pages — and it hid an unverified P0

This is the biggest hole, and it is invisible from any single page.

Of 39 `unverified` findings, **38 belong to just 7 pages, every one of which has ZERO survivors**:

| page | findings | survivors | unverified |
|---|---|---|---|
| paper-soak | 7 | **0** | 7 |
| chatops | 7 | **0** | 7 |
| prs | 6 | **0** | 6 |
| settings | 6 | **0** | 6 |
| synthesis | 5 | **0** | 5 |
| cicd | 4 | **0** | 4 |
| sports | 3 | **0** | 3 |

Every unverified record has `votes: 0, refutes: 0, why: []` and `_src: "run1"` — not "adjudicated and found weak," but **never adjudicated at all**. Worse, they are mis-tagged: the sports P0 carries `"_bucket": "refuted"` while sitting in the `unverified` list with an empty `why`. Anyone triaging by bucket would read "refuted" and drop a P0 that no one ever examined. Contrast the genuinely-refuted records, which all carry substantive `why` arrays (the crypto_v16b Brier refutation is two paragraphs of real argument).

**30% of the page surface has zero adversarial verification**, including 14 P1s and 1 P0.

### The unverified P0 is real, and stronger than its author claimed

I verified it myself, since no one had. `sports` — *"the starved 0.5/conf-0 stub renders as a real model probability."*

The **backend is honest**. `api/opportunities__snapshot.json`, 59 opportunities:
- `model_confidence`: `0.0` on **all 59**
- `model_prob`: `0.5` on 37, `None` on 22
- `model_notes`: `'uniform_prior'` on 22, `None` on **37**
- `reference_prob`: `None` on all 59

The **frontend throws the honesty away**. `sports.html:1388` guards on `model_notes === "uniform_prior"` only, and `:1424` renders `mdlTd.innerHTML = isUniform ? "—" : formatProbCell(op.model_prob)`. The 37 rows carrying `model_prob=0.5` have `model_notes=None`, so they miss the guard entirely and print `50.0`.

The authors *knew*. `sports.html:1620-1622`, verbatim:

> `// K↔M and M↔S both lean on the model probability, which is a meaningless 0.5`
> `// placeholder for uniform_prior futures — suppress those so a fake edge can't show.`

They scoped the guard to the **notes** channel and missed that MLB games emit the same starved shape through a **second, untagged** channel. This is exactly the `0.5/conf-0` result-shape that `monitoring/feature_starvation.py` (#1061) exists to detect.

Rendered proof, `evidence/render/sports.txt`: every MDL cell is `50.0`, and K↔M is arithmetically `50 − ask` — `NYM ask 46 → +4.0`, `NYY ask 49 → +1.0`, `PIT ask 47 → +3.0`.

And the hero **bypasses even the partial guard**. `bestEdgeOf` (`:1561-1565`) tries `edge_vs_reference_cents` first — `None` on all 59 — so it always falls through to `edge_vs_market_cents`, which is non-null on **exactly the 37 fabricated rows**. `posEdgeCount` (`:967-984`) applies no `isUniform` check at all. In the payload, 20 of those rows clear the `>= 1¢` bar; the render's cyan headline reads **"22 edges"**.

**100% of the sports page's headline edge count is a restatement of the market price with zero model information**, painted `var(--live)` cyan — the color the Pulse law reserves for *confirmed*. Prior-audit quick-win #05 ("show the model's own EV") is **not delivered**; it was half-delivered against the wrong channel.

**Fix:** guard on the universal starvation signal, not the notes string. `model_confidence === 0 || model_prob == null` → suppress Mdl, suppress K↔M/M↔S, and **exclude from `posEdgeCount`**. Surface `model_confidence` as a table column, not only in the drill-down popout (`:1670`) nobody opens. Better still, have the backend null `edge_vs_market_cents` whenever `model_confidence == 0` — it already does exactly this for the tagged rows, which is why their positive-edge count is 0.

**Close the process gap:** re-run adversarial verification on paper-soak, chatops, prs, settings, synthesis, cicd, sports before any of their findings enter the plan, and fix the `_bucket` mis-tag so "refuted" always implies a non-empty `why`.

---

## 2. The panel inventory's "32 empty" is ~60% noise — and paper-trading's `detail.json` was never re-captured

`panels_empty` conflates four unrelated things:

1. **Capture artifacts (9)** — all 9 paper-trading entries. Not empty.
2. **Deliberately-hidden sentinels** — `prs::Sentinel strip` is `<div id="prs-strip" style="display:none">` (`prs.html:66`), a polling-teardown hook with a source comment reading *"do NOT rename"*. It is **not a panel**. Same class: `festina::Overdue banner` (`festina.html:55`, `display:none`), `sports::Hidden page-controls strip` (`sports.html:746`, `display:none`).
3. **Correct empty states** — `cicd::4 · Repeat-offender failing jobs` renders *"no failed runs in current window — CI is green ✓"*. That is the feature working.
4. **Genuinely conditional error containers** — `promotion::Error banner` (`promo-errors`), `recommendations::Errors row`. Invisible on the happy path by design (see §4).

Realistically **~12 of 32 are worth a look**, not 32. Any plan sized off "32 dead panels" is sized off fiction.

### The contamination is not fully cleaned

The controller had `paper-trading.txt` re-captured, but **only the `.txt/.html/.png`**:

```
paper-trading.detail.json   14:25   <- CONTAMINATED RUN
paper-trading.html          14:38   <- corrected
paper-trading.png           14:38   <- corrected
paper-trading.txt           14:38   <- corrected
```

`paper-trading.detail.json` still reports `"visible_chars": 1211` against a corrected `.txt` of 5960. **This is the live proof of the `t.length > 100` settle-predicate bug**: 1211 > 100, so the audit reported "ok". paper-trading is now the one page whose console/XHR/error evidence is unusable — and it is the page most likely to have had real console errors. **Re-capture its `detail.json`.**

### Verdict on the paper-trading findings

The reviewer was **not** fooled. The "whole page renders zero data" finding was correctly refuted 3/3, and every surviving paper-trading finding cites `paper_trading.json` / `dx-strategies.json` payloads and `paper-trading.html` line numbers — the reviewer worked from source and API, routing around the bad render. **No surviving paper-trading finding is premised on emptiness.** The truth: the page is healthy — `DEGRADED · 6 books stale writer`, 16 books, `$786.0k` NAV, all 8 panels populated.

One thing the corrected screenshot shows that nobody filed: **the hero says `6 stale` but every STATUS cell reads `armed`.** The only way to identify the 6 is to notice the AGE column reads `51m` for equities vs `28s` elsewhere. The hero raises an alarm the table gives you no way to act on.

---

## 3. Eleven ADMIN write endpoints, zero exercised — including the irrevocable ones

The capture ran on an ANALYST key. `portal_routes.py` gates **11** endpoints at `require_role(Role.ADMIN)` — and `ops_dashboard.py` gates **zero**:

| line | route | consequence |
|---|---|---|
| 4195 | `POST /api/portal/halt-strategy` | halts trading |
| 4241 | `POST /api/portal/clear-killswitch` | **clears a trading halt** |
| 4284 | `POST /api/portal/approve-rec` | approves a recommendation |
| 4340 | `POST /api/portal/promote` | **promotes a model** |
| 4419 | `POST /api/portal/deprecate` | deprecates a model |
| 4969 | `POST /api/portal/cicd/run/{id}/rerun-failed` | |
| 5048 | `POST /api/portal/prs/{n}/merge` | **irrevocable merge** |
| 5470/5496 | `PUT`/`DELETE /api/portal/workspaces/{name}` | |
| 7597 | `POST /api/portal/chatops/actions/{id}/resolve` | |
| 7758 | `POST /api/portal/chatops/scrapers/{src}/run` | |

**Not one was reviewed.** These are the only endpoints on the dashboard that change the world — the highest-consequence surface, reviewed at zero coverage. Every panel finding is about whether a *number is honest*; nobody asked whether the *buttons are safe*.

`App.fetchJSON` (`portal.js:517-521`) throws a bare `Error("HTTP 403")` on a rejected write. Whether each of the 11 call sites catches that and tells the operator "you lack ADMIN" — versus dying silently or leaving a button spinning — **is undetermined and unreviewed**. `prs.html:644` fires the irrevocable merge behind a `confirm()`; its 403 path is unexamined.

Two live hazards worth naming:
- `auth.py:8` — *"If no keys are configured, all endpoints are open (backward compatible)."* Fail-**open**. If `SIBYL_DASHBOARD_ADMIN_KEY` is ever unset on gmk, all 11 writes — including `clear-killswitch` and `promote` — go public. I cannot read `/etc/sibyl/env` from frozen evidence, so **I cannot determine whether prod is currently fail-open**. That is worth ten minutes on gmk.
- `auth.py:52` maps `SIBYL_DASHBOARD_OPENCLAW_KEY → Role.ADMIN`. The MCP/OpenClaw surface, documented in CLAUDE.md as "read-only `mcp__sibyl__*`", authenticates at **ADMIN**. The read-only-ness is a convention on the tool side, not a role boundary.

**Fix:** a dedicated auth/mutation review pass with an ADMIN key and a scratch target; assert every write's 403 path renders an operator-legible message; add a startup **fail-closed** check that refuses to bind if no keys are configured and `SIBYL_AUTH_DISABLED` is unset.

---

## 4. Error, empty, and live-update states — reviewed only in their happiest configuration

Every capture was a single 1920×1080 happy-path snapshot of a healthy backend. Three whole state-classes are therefore unreviewed:

**Error states.** The `panels_empty` list is itself the evidence: `promo-errors`, the recommendations soft-fail row, `festina-overdue-banner`, `futures-synthetic-band`. These render *only* when a backend is down or a sub-read soft-fails. The `bootComposite()` pattern (#1062) wraps every section in `try/except → {error}` — **none of those `{error}` branches were ever rendered.** The one accidental glimpse we got is damning: `live.detail.json` console shows

> `"live composite fetch failed, falling back to individual loads: TypeError: Failed to fetch"`

The flagship trading page's **primary boot path failed during capture** and we reviewed its fallback. Nobody noticed. The composite path — the entire subject of perf PRs #1294/#1296 — was never actually observed on `live`.

**That same console explains the `live::3 measurement-health pill`**, which `panels_empty` lists as dead. It is not dead. `loadMeasurementHealth()` is called unconditionally (`live.html:174`), `el` is correctly bound (`:148`), and the function is fail-soft — a total network failure still prints `"measurement: —"` (`:439`). The rendered DOM shows `<span id="live-measurement-pill" style="margin-left:auto"></span>` — **empty**, while its sibling `#live-health-summary` populated with `"— 0 incidents · 0 service · 0 batch"`. The word "measurement" appears in **zero** characters of `live.txt`. The endpoint takes 0.690s standalone; the capture tore down mid-flight. **This is a timing artifact, not a dead panel** — but I want to be honest: *I cannot determine from frozen evidence whether the pill renders in a real browser.* Given `measurement-health` returns `status:"fail"` in prod with 1 of 6 series failing, whether quick-win #02 ("surface measurement-health = FAIL on the front door") actually shipped **is unresolved and needs a real browser to settle.**

**Live-update paths.** Only three WS subscriptions exist portal-wide: `live.html:203` (`kill_switch_change`), `chatops.html:1096-1097` (`chat_action_state_change`, `scrape_completed`). None were exercised. The `LiveEventBus` is **process-local** (`portal_routes.py:225`), and `kill_switch_change` is published from exactly two places — `portal_routes.py:4231` and `:4274`, i.e. **only the two ADMIN endpoints**. An engine auto-trip (VPIN/drawdown) in the LiveTrader process never reaches it. To the team's credit this is known and mitigated — `index.html:51-54` documents it and makes the HALT cell poll-driven — and `live.html:192` carries an honest note that the `recommendation_*` events "are never published, so poll instead of listening dead." That is the system being honest about itself. But it means the WS is decorative for safety, and **no one verified the poll fallbacks actually cover what the dead subscriptions promise.**

**Fix:** a fault-injection capture pass (kill PG / stub a 500 / drop the composite) and re-screenshot. This is the only way the `{error}` branches, the soft-fail rows, and the conditional banners ever get looked at.

---

## 5. Two coverage numbers that should embarrass the tooling

**DOM assertions are inversely correlated with page importance.** 14 of 23 pages run **zero**:

> alpha-health, cicd, futures, paper-soak, **paper-trading**, positions, promotion, prs, **pulse**, recommendations, risk-lens, sports, synthesis, tomorrow

**`pulse` — the flagship front door — has zero assertions. `paper-trading`, the page that was silently broken, has zero. `sports`, which carries the P0, has zero.** The pages with assertions are `live` (6), `risk` (4), `strategies` (2). The audit's `configs/dashboard_visual_assertions.yml` says *"Add assertions for shipped pages only"* — yet 14 shipped pages have none. Combined with the `t.length > 100` settle predicate and the swallowed `except PlaywrightError: pass`, the visual audit is **structurally incapable of failing** on the pages that matter most. Fix the predicate to await in-flight XHR quiescence honoring `--settle-ms`, stop swallowing the timeout, and add at minimum one `min_chars` assertion per panel mount on all 23 pages.

**The responsive surface is 100% unreviewed.** `dashboard_visual_audit.py:994-995` hardcodes `--viewport-width 1920 --viewport-height 1080`. The portal defines **5 breakpoints** — `max-width: 1000px / 900px / 820px / 700px / 600px`. Every single one was captured at a width above all of them. Not one breakpoint has ever been looked at. Given 17-column dense tables (`paper-trading` panel 2) and `grid-template-columns: repeat(4, 1fr)` Greeks grids, the sub-900px layouts are unknown territory. **Fix:** add a second capture pass at 820px and 600px.

**Accessibility is nominally present, substantively thin.** Across the entire portal: 22 `aria-label`, 16 `role=`, 9 `tabindex`, 14 `:focus-visible`, 3 `skip-link` — but only **2 `aria-live` regions** in a dashboard whose whole premise is live-updating money, halts, and NAV. A screen-reader user gets no announcement when the HALT cell flips or the verdict hero goes BREACH. No reviewer raised this; a screenshot cannot. Worth one targeted pass, not a page-by-page fan-out.

---

## What I could not determine

- **Whether the `live` measurement-health pill renders in a real browser** (§4). Needs a browser, not frozen evidence.
- **Whether prod is currently auth-fail-open** (§3). Needs `/etc/sibyl/env` on gmk.
- **Whether `chatops`' WS subscriptions are live** — `chat_action_state_change` is published from `chat_ops/notify_listener.py:227` and `chat_ops/actions.py:161`, which run in the ChatActionsListener process, not the dashboard's. Given the bus is process-local, these are likely dead-listening the same way `live`'s `recommendation_*` events were. I could not confirm whether a cross-process bridge exists. **Worth a specific check** — chatops is the approval substrate, and 7 of its findings were never verified either.
- **The 22-vs-20 gap** in the sports edge count (render says 22, payload yields 20). Snapshot skew between the API capture and the page capture is the likely cause; it does not affect the P0's mechanism.

---

## Ranked close-out

1. **Verify the 7 unverified pages** (38 findings, 14 P1 + 1 P0) — and ship the sports P0 fix: guard on `model_confidence`, not `model_notes`, and exclude starved rows from `posEdgeCount`.
2. **Review the 11 ADMIN write endpoints** — coverage is currently zero on the only surface that changes the world. Check the fail-open default on gmk.
3. **Fix the visual audit** — settle predicate, unswallowed timeout, assertions on all 23 pages starting with `pulse`.
4. **Fault-injection + multi-viewport capture pass** — the only way error states and 5 unreviewed breakpoints get seen.
5. **Re-capture `paper-trading.detail.json`** (5 minutes) and re-classify `panels_empty` into {artifact, hidden-sentinel, correct-empty-state, real} before anyone sizes work off "32 empty panels."

One meta-point worth carrying into the plan: this review's own failure mode was **the tooling reporting green on the pages it could not see** — the same failure it found in the dashboard. `t.length > 100` on the audit is `model_notes === "uniform_prior"` on sports: a check scoped to one channel, silently passing everything that arrives through the other.