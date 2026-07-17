# Dashboard panel-by-panel review — findings & remediation design

**Date:** 2026-07-17
**Scope:** all 23 ops-portal pages / 212 panels, graded on truthfulness · liveness · design · perf · UX
**Status:** design — implementation plan follows in `docs/superpowers/plans/`
**Predecessor:** the 2026-07-10 audit (claude.ai artifact `sibyl_dashboard_audit`) → became
`docs/superpowers/specs/2026-07-10-portal-pulse-redesign-design.md` → shipped as Pulse Waves 0–3
(#1281–#1295). **This document grades that work and continues it.**

---

## 1 · One-line finding

The redesign shipped an **honesty band** whose central number overstates real money by **8.2×**,
sitting 18 pixels below a topbar that re-blends paper and live on all 23 pages — because the spec
governing it said, in writing, *"presentation-only: zero endpoint, data-semantics, or measurement
changes."*

**The form of honesty shipped. The substance was scoped out — deliberately, in advance.**

Real capital on this platform is **$23,745.72** of a **$980,738.18** book (2.4%). One Public.com
equity position. Kalshi is $0.00.

---

## 2 · Method

Read-only throughout. Nothing on gmk or the dashboard was changed.

- **Live evidence, frozen once:** all 23 pages rendered through headless Chromium against
  **production** gmk data (screenshot + post-JS visible text + DOM + per-XHR/console detail), plus
  all 63 `/api/portal/*` payloads with sizes and timings. Agents graded a frozen evidence set from
  local files — no 23× SSH stampede, identical evidence for every reviewer.
- **Source pinned to production:** a worktree at `9d021b84`, byte-identical to gmk's HEAD. *The
  primary checkout was 75 commits stale and its files differed from what rendered* (e.g.
  `paper-trading.html` 878 lines local vs 916 in prod). The first fan-out was killed and re-run
  after this was caught.
- **23 per-page reviewers** (one per page, all five axes) → **every finding adversarially verified**
  by 3 independent skeptics on distinct lenses (evidence / already-handled / invariant), each
  instructed to default to REFUTED → **8 cross-cutting critics** → **6-model expert panel**
  (Gemini · Grok · DeepSeek · GLM · Kimi · Mistral; OpenAI hit its billing quota).
- **~670 agents, ~64M subagent tokens.** Two runs hit the session usage limit and were merged: they
  starved on *different* pages, so the union recovered more than either alone.

**Result: 171 distinct findings — 127 survived, 44 refuted (26% kill rate).**
Survivors: **8 P0 · 52 P1 · 50 P2 · 17 P3**. By axis (of the 100 with a full record):
truthfulness 62, liveness 16, design 8, perf 7, ux 7.

**Evidence caveat — 27 of the 127 survivors rest on weaker ground.** Run 1's serializer persisted only
`page/panel/severity/summary/votes` for its refuted bucket. The 39 findings starved by the session
limit were recovered from that bucket, so their `evidence`, `proposed_fix` and `id` fields were
already lost by the time they reached verification. Those verifiers were handed a claim with no
citation — several said so explicitly ("evidence/failure/fix all 'undefined', so as submitted it was
unfalsifiable — but I reproduced its mechanical core independently in source"). **Their verdicts
therefore rest on independent re-derivation, not on the original reviewer's citation.** They are
marked by `axis: null` in `00_verified_findings.md`. Treat them as leads to re-confirm, not as
citation-backed findings. This includes one of the eight P0s (`sports`).

Full artifacts: `docs/audits/dashboard_2026-07-17/` — 8 critic reports + `00_verified_findings.md`.

---

## 3 · The scoping decision is the root cause

Read line 11 of the spec the prior audit became:

> `docs/superpowers/specs/2026-07-10-portal-pulse-redesign-design.md:11-12`
> *"The redesign is **presentation-only**: zero endpoint, data-semantics, or measurement changes.
> Every page keeps its data, actions, and slugs; it changes what the eye meets."*

The 2026-07-10 audit produced two kinds of finding — **data-semantics bugs** and **presentation
bugs**. The spec scoped in the presentation half and scoped out, in writing, **exactly the half that
carried the honesty**. Waves 0–3 then executed that spec with real discipline: every Wave commit is
titled `feat(dashboard): Wave N — <page> to the Pulse design system`, and **not one touches
`positions/`, `nav.py`, or a reconciler**.

**So "the form shipped, the substance didn't" is not a delivery failure. It is the delivered scope.**
The team did what it wrote down. The defect is in the scoping decision, and it is the most important
thing in this document.

**Rule adopted going forward:** a UI change that *renders a verdict about data correctness* may not
be scoped independently of that data's semantics. Ship the predicate and the pixel together, or ship
neither.

---

## 4 · Scorecard — the 2026-07-10 promises

| # | Promise | Grade | Basis |
|---|---|---|---|
| 01 | PAPER watermark + split `$0 live alpha` from blended NAV hero | **HALF-DONE** | Band shipped verbatim; `live:` still means broker-connected. **Topbar re-blends on all 23 pages** (new) |
| 02 | Surface `measurement-health = FAIL` on the front door | **DELIVERED** (with a hole) | `pulse.txt:144` `measurement: FAIL`, twice. But `bracket_coherence` has **zero** renderers, and Soak self-contradicts |
| 03 | Dedupe the quadruple-counted equities ledger (~$327 phantom) | **NOT-DONE — correctly** | The diagnosis was **wrong**; 3/3 verifiers refuted it. See §6 |
| 04 | Fix the false "reconciled 35d" hero | **OVERCORRECTED** | False alarm inverted into false all-clear |
| 05 | Sports: model's own EV; kill false `ODDS_API_KEY` banner | **Banner DELIVERED · EV NOT-DONE** | |
| 06 | Skeleton loaders — end the 5–9s blank LOADING | **HALF-DONE (16/23)** — *and it blinded the oracle* | §7 |
| 07 | Drop settlement-mirror ghost + collapse horizon dupes | **Ghost HALF-DONE (2 pages, not the ledger) · Dupes NOT-DONE, correctly** | §6 |
| IA | 23 → 13 pages · kill-recs drawer · retire `tomorrow` | **NOT-DONE — silently dropped** | |

---

## 5 · Root causes (7 causes ⇒ ~62 of 100 verified survivors)

### RC-1 · "live" means five different things, and the flagship number is 97.6% simulated
**23 pages · P0**

There is **no predicate anywhere in the system for "is this real money?"** — so every consumer
invented one. On the same screen:

| Rendering | Location | What "live" actually means |
|---|---|---|
| Topbar `● LIVE` (green) | `portal.js:674` | the websocket is connected |
| `live:` account prefix | `positions/nav.py:142` | a broker client is configured |
| "LIVE NAV · REAL CAPITAL" | `pulse.html:210` | real capital (the only honest use) |
| PRODUCTION "live in trader" | `models.html:113` | registry status == production |
| Options proxy "Mode: live" | `markets.html:514` | `--no-dry-run`, against **paper** Alpaca |

From `api/portfolio/nav` (`breakdown.live_cash` = `{"live:kalshi": 0, "live:equities-alpaca": 9972877}`;
`breakdown.live_value` = `{"live:equities-alpaca": 7129924, "live:public": 2374572}`):

```
total_nav                        $980,738.18   <- topbar "NAV $980.7k", all 23 pages
  paper books                    $785,964.45   (80.1%)
  Alpaca PAPER, labelled "live:" $171,028.01   (17.4%)
  ---- actually real capital ---- $23,745.72   ( 2.4%)
```

`reconcilers/alpaca.py:48` hardcodes `account: str = "live:equities-alpaca"`, never derived from
`AlpacaClient.is_paper` (`client.py:1037`); `nav.py:142` folds every `live:*` into `live_cash`.
The prefix is a **label**, and a label is the wrong type for this.

### RC-2 · The topbar defeats the honesty band on 23/23 pages — using a split the backend already computed
**23 pages · P0 · highest leverage in the review**

`portal.js:160-171` renders `total_nav_cents` / `day_pnl_cents` into the **app shell**, so it is on
every page, byte-identical across all 23 captures: `SIBYL / NAV / $980.7k / DAY P&L / +$9.7k`.

Eighteen pixels below it, `pulse.html:204-214` renders **"2 · HONEST MONEY — demoted below skill ·
split, never blended"**, ghosts the paper tile, and anchors on a cyan `$0 · LIVE-CONFIRMED ALPHA P&L`.

The backend **already did the work and the frontend throws it away**:

```json
"day_pnl_cents": 968785, "day_pnl_source": "total",
"paper_day_pnl_cents": 13851, "curve_source": "history"
```

`day_pnl_source`, `paper_day_pnl_cents` and `curve_source` appear **nowhere** in `pages/*.html` or
`js/*.js`. The `+$9.7k` flashing green on every page is $9,687.85, of which $138.51 is the paper
books and ~$9,549 is the Alpaca **paper** account.

### RC-3 · A single timestamp standing in for a distribution (twice, in opposite directions)
**P0**

The positions hero reads `0 · CLEAN · ledger matches all brokers · RECONCILED 7m` while **44 of 75
rows (59%, $57,292.06 of $95,274.44) have not been broker-compared in 1–41.2 days**, and their DRIFT
cells still print `0`. Both verdict and freshness chip derive from the **newest** row's timestamp.

The 2026-07-10 audit flagged the **inverse**: a standing red "reconciled 35d ago · STALE" derived
from the **oldest** unchanged row. **The fix swapped `min` for `max` — inverting a false alarm into a
false all-clear**, which for a reconciliation verdict is strictly the more dangerous failure.

### RC-4 · The measurement FAIL is real, but not what we thought — and the detail page contradicts itself
**P1**

`measurement-health` returns `status:"fail"` in production. It is **not** bracket coherence
(#1333/#1339 fixed the re-emission dedup and demoted it to `warn`). The only `fail` is weather:

> `[fail] stale_open: 609 open prediction(s) aged past the 2d weather resolution window (oldest
> 17.0d) and never settled — a settlement-stream drop; these predictions are permanently un-scored`

The front door surfaces it correctly (`pulse.txt:144`, and red here **is** law-conformant —
`spec:28` enumerates "measurement FAIL" under `--breach`). But:
- `bracket_coherence` has **zero renderers** — one hit repo-wide, a *code comment* at `live.html:426`.
  It is the successor to "the word *sleeve* appears 0 times in the frontend."
- `paper-soak.txt` renders the identical **609 aged-open rows** as `FAIL` (`:125`) and as green
  `✓ PASS` (`:132`) **seven lines apart** — and the front-door pill's tooltip says *"Open Soak (g p)
  for detail."*

### RC-5 · The oracle cannot tell "rendered" from "skeleton", and says `ok` either way
**P1 · see §7**

### RC-6 · Convergent cohorts summed as diversification
**P1**

`breakdown.paper` shows six equities books at `2534565 / 2534565 / 2545529 / 2547302 / 2534565 /
2534565` — **$152.3k of "paper diversification" that is one $25k strategy plus five copies**, summed
into the hero as six. Not a read bug (§6) — a **labelling** gap: these horizons are *convergent until
their force-exit cap binds* (90d on an 8-day-old book ⇒ ~2026-10-06).

### RC-7 · Payload weight
**P2** — `chatops/overview` **809 KB**, `live` 218 KB, `risk/series` 211 KB, `portfolio/nav` 175 KB;
slowest `cicd` 5.35s, `validator_progress` 2.87s. Root causes per-route in
`scratchpad/critics/perf-and-tooling.md`.

---

## 6 · Where the prior audit was WRONG (and not shipping it was right)

**The "~$327 phantom" (quick win #03) was a misdiagnosis.** Three independent adversarial verifiers
refuted it:

- `ops_dashboard.py:396,422` globs `equities_value_*d_ledger.json` behind a `seen_files` dedup set
  that **already exists** (its comments cite the 2026-06-06/06-09 audits — it predates the audit that
  "found" the bug).
- The four books have distinct write timestamps, start dates, and trade counts (206/210/210/**348**).
- The convergence is **forced**: `horizon` = `max_holding_days` is a force-exit cap. On books opened
  2026-07-08, no 90/120/250/252-day cap can have fired. The only differentiating lever is **inert**,
  so identical holdings are the *necessary* outcome — and 30d/60d, whose caps *have* bound, genuinely
  diverge.

The audit saw four identical numbers and inferred a read bug. It was a **physics** result. Shipping
the prescribed dedupe would have **destroyed real signal** (252d runs 348 trades at −0.09 Sharpe vs
120d's 210 at −0.04). *The instinct was right; the diagnosis was wrong; nobody re-derived the
instinct.* → RC-6.

**Also corrected in this review:** the controller's own initial attribution of the `measurement-health`
FAIL to crypto bracket coherence was **wrong** (→ RC-4), and an initial "paper-trading is a dead page"
P0 was **false** — the page is healthy (5210 chars, 16 books, $786.0k NAV); the *audit tool* had
captured it mid-load (→ §7). Both were caught by verification, not by the original reviewer.

---

## 7 · The oracle (why a dead panel would ship silently)

`scripts/dashboard_visual_audit.py` runs hourly and guards this dashboard. Three compounding defects:

1. **`:598` — `t.length > 100`.** The settle predicate is satisfied by the **skeletons themselves**.
   A page that paints 8 `loading…` placeholders instantly sails through. `--settle-ms` is therefore
   satisfied at ~0ms — raising it to 12000 changes nothing.
2. **`:609` — `wait_for_load_state("networkidle", timeout=2000)`.** The only wait that covers in-page
   XHRs is **hardcoded** and ignores `--settle-ms`. Any endpoint slower than ~2.25s is captured
   mid-load. `validator_progress` is 2.87s.
3. **`:610` — `except PlaywrightError: pass`.** That timeout is **silently swallowed**.

Net: the audit is **structurally incapable** of distinguishing "panel rendered" from "skeleton
rendered", and reports `ok` either way. It reported `paper-trading ok · xhr=11 · 4xx/5xx=0 ·
console-err=0` while capturing all 8 panels on `loading…`. **13 of 23 pages have no DOM assertions at
all.** "visual-audit 23/23 clean" means only *no console errors and no 4xx/5xx* — never that anything
painted.

This is the same silent-failure class as the `%U` and filter-drop lessons: **success returned for
dropped input.**

---

## 8 · Expert-panel rulings, and the one we overturned

Six models ruled on three disputes. **Unanimous on Dispute 2** (staleness): never replace one scalar
reduction of a distribution with another — that is inverting polarity, not fixing. A reconciliation
verdict must be a **conservative conjunction** (`CLEAN` iff *every* row is fresh), must **display the
distribution** (`44/75 stale · max 41d · $57,292`), and must **default to not-clean**. Any aggregation
change requires adversarial fixtures: all-fresh / all-stale / mixed / single-outlier / empty.

**Split on Dispute 1** (topbar vs ledger first): Grok + Mistral said ledger-first; Gemini, DeepSeek,
GLM, Kimi said topbar-first. **GLM identified the framing error and it is accepted:**

> The topbar is a **consumer** defect (correct data, discarded). The LIVE NAV tile is a **producer**
> defect (wrong data). Two independent bugs sharing a symptom — the "complicity" dilemma was
> manufactured.

**Adopted rule:** *a presentation fix is legitimate when it stops discarding truth the backend already
computes; it is complicity when it manufactures the appearance of resolution for a data defect that is
still live.*

**GLM's gating question — and the empirical answer that overturned four panelists.** GLM noted nobody
had established whether the falsification test depends on the ledger's account-label semantics. It
does not:

- `trading/sleeves/options_sleeve.py` replays `data/options_trades.jsonl` (strategy-tagged via
  `OrderRequest.strategy`) into per-strategy cash+position state. Its **only** reference to `nav.py`
  is a comment.
- Every consumer of `positions/nav.py` is a dashboard surface: `portal_routes.py`, `live.html`,
  `pulse.html`, `ops_dashboard.py`, `portal.js`, `positions_reconcile.py`.

**`positions/nav.py` is a dashboard-only read model; the Aug-19 test runs on a separate track.** The
ledger fix therefore **cannot perturb the pre-registered test**. DeepSeek's, Kimi's and Mistral's
deferral rulings rest on a false premise. **Gemini's ruling stands: topbar day 1, ledger by day 3.**

---

## 9 · Plan

### Tier 0 — stop the active lie (days 1–2 · no money-code risk)

- **T0-1 · Topbar split.** `portal.js:160-171`: render `NAV $786.0k sim · $23.7k real`; gate Day P&L
  on `day_pnl_source`; use `paper_day_pnl_cents`. Retires the pulse P0, the live P0, and the
  "never blended" credibility problem across 23 pages. **Do this before Wave 4.**
- **T0-2 · Recolor `● LIVE`.** Green is reserved for *published-beats-control*. "Websocket connected"
  is not that → `● CONNECTED`, neutral.
- **T0-3 · Fix the oracle *before* touching money code** (GLM's sequencing): settle predicate keyed on
  real data markers (not `text.length`), honor `--settle-ms`, **delete `except: pass`** and fail loudly.
  Then **re-scan all 23 pages — the 127 may be an undercount.**
- **T0-4 · Interim caveat on the LIVE NAV tile** until T1-1 lands: show real $23.7k cyan / mislabelled
  $171.0k amber + "ledger fix in flight". Do not leave "real capital" unqualified.

### Tier 1 — the substance (days 3–7 · proven safe by §8)

- **T1-1 · Ledger realness tier.** Derive from `AlpacaClient.is_paper` at reconciler construction;
  `paper:` / `broker-paper:` / `live:`. `nav.py:142`'s prefix test keeps working; every consumer
  (pulse, live, positions, risk, futures, models, strategies) inherits the correction for free.
  Minimal diff — do **not** redesign the tier system beyond these three.
- **T1-2 · Reconciliation as a distribution.** `CLEAN` iff all rows fresh; render
  `75 rows · 31 current · 44 stale (max 41d, $57,292) · 0 breach`. Default not-clean. Adversarial
  fixtures mandatory (§8).
- **T1-3 · De-polysemize "live"** in UI copy: topbar `● CONNECTED`; models `registry: production
  (paper-routed)`; markets `Mode: no-dry-run → paper endpoint`.
- **T1-4 · Resolve the Soak FAIL/PASS contradiction** (RC-4) and give `bracket_coherence` one renderer.
- **T1-5 · Cohort-convergence label** (RC-6): state that horizons are convergent until their cap binds,
  and *when* each lever first becomes live. Do **not** dedupe.

### Tier 2 — after 2026-08-19

Wave 4 design migration · IA 23→13 · kill-recs inbox drawer · perf envelope (RC-7) · the P2/P3 tail.

### Deliberately NOT before 2026-08-19 (near-unanimous panel)

- **No Wave 4 design migration.** The old-language pages render. Fix `alpha-health` / `paper-soak`
  **content** (they predate the measurement build) — not their design language.
- **No interim-estimate panels**, no "honest preview" backdoor. Accrual only (`n/30`, maturity,
  time-to-verdict). The writer's null-below-floor behavior is **correct** — do not "fix" it.
- **No retroactive rescoring** of the 609 weather rows. Stop the leak forward; keep the scar; keep the
  FAIL red.
- **Not all 127.** Triage to money/measurement integrity; annotate the rest and backlog them. A
  badly-shipped fix in money code is worse than the original defect.

---

## 10 · Process corrections earned here

1. **Verify the checkout before reviewing.** The primary checkout was **75 commits stale**; the first
   fan-out was grading source that differed from what rendered. Pin a worktree to the deployed SHA.
2. **A tool's `ok` is a claim that needs its own evidence.** The oracle's `ok` meant "no console
   errors", not "it rendered". Ask what a green check *actually asserts*.
3. **The loudest number in a payload is not the failing one.** The crypto forensics were correct and
   irrelevant; the `fail` was weather. Grep for the failing status, don't anchor on the scariest note.
4. **Unverified ≠ refuted.** `survives = votes > 0 && refutes < ceil(votes/2)` silently classified
   47 session-limit-starved findings as *refuted*. Absence of verification is not disproof.
   **A lossy serializer is a silent evidence-destroyer.** Persisting a reduced record for the
   "refuted" bucket cost 39 findings their citations before they could be re-verified (§2 caveat).
   Serialize the *full* record for every bucket — the cheap field you drop is the one the next phase
   needs.
5. **The prior audit's instinct outlived its diagnosis.** Refuting a mechanism does not discharge the
   smell that produced it (§6 → RC-6).

---

## 11 · Open questions

- **RC-4 residual:** after correct `(event, model)` keying + re-emission dedup, ~40% of crypto ladders
  still show Σp ∉ [0.8, 1.25] (mean 1.4171) while a hand-checked event is perfectly coherent
  (`KXETH-26JUL1614`: 75 legs, Σp = 0.9993). Hypothesis: the ladder's contract set changes across
  re-emission cycles, so "latest row per contract" unions contracts last-predicted in different
  cycles — never a coherent snapshot. **Unresolved.** Not load-bearing for Aug-19 (bracket_coherence
  is `warn`, not `fail`).
- **Weather stale_open:** 609 permanently un-scored predictions is a settlement-stream drop with a
  root cause not established here.
