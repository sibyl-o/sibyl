I read the frozen evidence, the pinned source at `9d021b84`, and the merged findings. Here is what the per-page agents structurally could not see.

---

# Cross-cutting review — perf & review-tooling

## Part 1 — PERF

### The headline is wrong about where the bytes are

The controller's brief says `chatops/overview=809KB` and a prior finding attributes 397KB of it to the `recent` stream. That's the *second*-biggest section. Actual composition of `/private/tmp/.../evidence/api/chatops__overview.json`:

| section | bytes (re-serialized) | share |
|---|---|---|
| `lessons` | **463,947** | **53.8%** |
| `recent` | 397,607 | 46.1% |
| everything else (`pending`, `voice`, `photo`, `scrapers`, `digests`, `generated_at`) | 1,258 | 0.1% |

Two sections are 99.9% of the payload. Nothing else on that endpoint is worth touching.

---

### P1 — `chatops/overview`: 280KB of `lessons.detail` that provably has no reader

`portal_routes.py:8961-8968` ships `LessonsStore().list_recent(days=7, limit=500)` through `le.to_dict()` — every field, all 500 rows.

The page has exactly **two** consumers of that stream (`chatops.html:1069-1071` → `renderAutoActions`, `renderLessons`). I traced every field:

- `renderAutoActions` (`chatops.html:851-885`) reads `created_at`, `source`, `kind`, `domain`, `summary` (truncated to 120 chars). Nothing else.
- `renderLessons` (`chatops.html:962-1011`) reads `id` (for the `byId` drill-through map), `created_at`, `source`, `kind`, `domain`, `summary` (truncated to **160** chars), `confidence`.
- `detail` and `links` are read in **one place only** — `renderSynthCard` (`chatops.html:908-910`), which is called exclusively from `renderLessons`'s `lessons.filter(l => l.kind === "synthesis")` (`chatops.html:977`).
- `superseded_by` and `caused_by_ticket_id` appear **zero times** in the entire page (`grep` returns nothing).

The payload's kind distribution: `Counter({'manual': 271, 'anomaly': 184, 'routine_outcome': 38, 'synthesis': 7})`. So `detail`/`links` are needed on **7 of 500 rows**.

| field | total bytes | bytes on synthesis rows | **dead bytes** |
|---|---|---|---|
| `detail` | 260,401 | 19,108 | **241,293** |
| `links` | 40,440 | 6,034 | **34,406** |
| `superseded_by` | 2,000 | — | **2,000** |
| `caused_by_ticket_id` | 2,000 | — | **2,000** |

**279,699 bytes — 34.6% of the whole composite — is fetched on every ChatOps boot for zero rendered pixels.** A projection that keeps `detail`+`links` only when `kind == "synthesis"` takes `lessons` from 463,947 → ~184,000 bytes with **no frontend change at all** (the client already guards `s.detail || {}` / `l.links || {}`).

The precedent for doing this is *in the same handler*: `_list_digests(..., include_body=False)` at `portal_routes.py:8949-8951`, whose docstring (`portal_routes.py:3360-3366`) says explicitly "the composite passes `include_body=False` to keep the boot payload light… the page lazy-loads full content via the standalone route on expand." The author knew the pattern and applied it to the 900-byte section, not the 464KB one.

**Fix:** `LessonsStore.list_recent(..., detail_for_kinds={"synthesis"})`, or a `_project_lesson(le)` helper in `portal_routes.py`. Applies to `/api/portal/lessons` too (`chatops.html:844`/`:897` fetch that route at `limit=500` on the fallback path — same payload, same waste).

---

### P1 — `chatops/overview`: `recent` ships 500 rows to satisfy one integer

`portal_routes.py:8903-8911` returns `list_recent(kind=None, limit=500)`. The consumers:

- `renderRecent` (`chatops.html:507`) — `.slice(0, 50)`
- `renderStats` (`chatops.html:1058`) — `.slice(0, 200)`, then filters to the last 24h
- `renderStrip` (`chatops.html:415`) — `recent.filter(a => a.status === "expired" && isActionableKind(a.kind)).length` over **all 500**

Only `renderStrip` needs rows 200-500, and it needs them for a single scalar (`_hero.expired`) and reads only two fields (`status`, `kind`). Rows 200-500 cost **239,357 bytes**.

And that hero integer is itself the "mis-windowed" defect flagged as unverified elsewhere — "expired in the recent window" is not a *window*, it's "however many rows the limit happened to return." It drifts with volume. Computing an honest, time-bounded expired count server-side (`expired_24h` / `expired_7d`) both fixes the semantics **and** unlocks capping the stream at 200.

`payload` is 227,388 of the 397,607 bytes and is reduced client-side by `payloadSummary` (`chatops.html:187-217`) to ≤140 chars. It's needed raw only for the top 50 (22,658 bytes) and the `pending` stream.

**Fix:** honest server-side `expired_*` counts → cap `recent` at 200 → drop `payload` beyond row 50 (or emit a server-computed `payload_summary`; note that duplicates the JS reducer in Python and will drift — prefer the cap).

**Combined chatops/overview: 809KB → ~230KB (−72%).**

---

### P0 (perf) — `/portfolio/nav`: 981 curve points × 5 fields to draw a 70×18px sparkline

`portal_routes.py:3497-3507` builds `out["curve"]` from `navmod.history(window_h=window_h)`. The captured payload:

```
curve[0] = {"ts": "2026-07-09T18:35:45.344804+00:00", "nav_cents": 92991787,
            "paper_equity_cents": 78547906, "live_cash_cents": 9774010,
            "live_value_cents": 4669871, "live_unrealized_cents": 136877}
```

`curve` = **185,742 of the endpoint's 186,703 bytes (99.5%)**. And it is **80% of the entire 233KB `/api/portal/live` composite** (`live.json` section sizes: `nav` 186,703, `trading` 30,941, `data_freshness` 9,361, all others <2.4KB).

Every consumer reads exactly one field per point:
- `portal.js:766-767` — `curve.map(p => p.nav_cents)` → `Spark.render(..., width: 70, height: 18)`
- `live.html:359` — `.map(p => (p.nav_cents || 0) / 100)`

That is **981 points into 70 pixels — 14 points per pixel** — and 4 of the 5 numeric fields per point are never touched. The `ts` is a 32-char ISO-8601 string with **microseconds**; no consumer parses it at all (the Spark takes a bare array).

Three independent wins, in order of ratio:

1. **`pulse.html:282` fetches `f("/api/portal/portfolio/nav?window_h=168")` — `curve` defaults to `True` (`portal_routes.py:4481`) — and pulse renders no curve.** `grep -n "curve" pulse.html` → **zero hits**; it reads 5 scalars (`pulse.html:202-212`: `total_nav_cents`, `live_cash_cents`, `live_value_cents`, `paper_equity_cents`, `n_paper_books`). Pulse polls every 30s (`pulse.html:302-305`). **Adding `&curve=false` is a one-character-class change that removes 175KB per boot and per poll.**
2. **Two URLs, same body, never coalesced.** `portal.js:765` requests `?curve=true&window_h=168`; `live.html:341` requests `?window_h=168`. `App.fetchJSON`'s coalescer keys on the literal URL string (`portal.js:507` — `this._fetchCoalesce[url]`), and so does the browser HTTP cache. Semantically identical, **two full 175KB fetches**, one every 60s and one every 30s. `_NAV_CACHE` keys on `(curve, window_h)` (`portal_routes.py:1611`) so the server does coalesce — but the wire doesn't.
3. **Slim the point.** `{ts_epoch, nav_cents}` ≈ 20 B/pt → 981 pts ≈ 20KB, **−165KB (−89%)** with no visual change. Keep the fat point behind an explicit `?fields=full` if `portfolio_nav_history` ever gets a real chart.

**The load-bearing comment at `live.html:184-188` is false.** It says: *"that response is browser-cached (stale-while-revalidate, see the /portfolio/nav allowlist in ops_dashboard._SecurityHeadersMiddleware), so the redundant fetch is a cache hit — no 173KB tunnel round-trip."* The header set at `ops_dashboard.py:2905` is `"private, max-age=10, stale-while-revalidate=60"`. At a **30s** poll, `max-age=10` is always expired, so SWR serves stale *and fires the revalidation*. `grep -rn "ETag" ops_dashboard.py portal_routes.py` returns hits **only at `portal_routes.py:4021-4051`, on the page-fragment HTML route** — no API JSON emits an ETag, so no revalidation can 304. **The 175KB crosses the wire on every single 30s poll.** SWR removed the *wait*, not the *bytes*, and the comment records the opposite. This is the same class of defect as quick-win #04: a mitigation that was believed complete and is not.

---

### P2 — `risk/series` is *not* the bug it looks like. Say so.

211KB / 3212 points looks like unbounded history. It isn't: `portal_routes.py:1860` already does `"points": _downsample(windowed, max_n=200)`, and 16 strategies × 200 = 3200 ≈ the observed 3212. Somebody already fixed the real bug.

What's left is purely **encoding density**: `{"ts": "2026-07-09T19:43:54.464207+00:00", "equity_cents": 50000186}` = ~62 bytes for 2 values, of which the microseconds are noise no chart can use. 224KB / 3212 = **69.7 B/pt**. Epoch-seconds + int ≈ 28 B/pt → ~90KB (−57%). Parallel arrays (`{"t":[…],"e":[…]}`) → ~40KB (−80%).

I'm flagging this explicitly because a "big payload ⇒ no limit" reflex would send someone to add a `limit` param that already effectively exists. **This is a serializer fix, not a query fix.**

---

### P1 — `validator_progress` (2.87s): the handler ignores the parameter its own loader added for it

`portal_routes.py:4797` calls `load_outcomes()` — **no arguments**.

`validator_outcome_ledger.py:345-365` docstring, verbatim:

> *"With no filters this is the legacy full read (every row…). When `domain` / `settled_since` / `settled_until` are given, rows are filtered DURING the line-by-line parse and non-matching rows are discarded immediately, **so a bounded read (gate fold window, live-trial OOS window, dashboard panel) never materializes the full ~10^5-row ledger into memory.**"*

The dashboard panel is named in the docstring as the reason the parameter exists. Four lines later the handler computes `cutoff_30d = now - timedelta(days=30)` (`portal_routes.py:4804`) and uses it only for *post-hoc bucketing*. **`load_outcomes(settled_since=cutoff_30d)` is a one-line fix** that pushes the filter into the parse loop.

Compounding it: the handler is `async def` (`portal_routes.py:4770`) and the read is fully synchronous — **it blocks the event loop for 2.87s, stalling every concurrent request process-wide**, including the kill-switch/halts reads. Every other heavy section in this file wraps its blocking read in `asyncio.to_thread` (`portal_routes.py:8895`, `:8913`, `:8929`, `:8945`, `:8973`). This one doesn't. There is also **no cache of any kind** on this route.

Three independent one-liners: `settled_since=`, `await asyncio.to_thread(...)`, and a `SingleFlightTTL(60)`.

---

### P1 — `cicd` (5.35s): TTL == poll interval, and no single-flight → guaranteed dogpile

`_CICD_CACHE = _TTLCache(ttl_seconds=30.0)` (`portal_routes.py:1399`). `cicd.html:347` polls on **30000ms**. A 30s TTL against a 30s poll races on every tick — the single-tab hit rate is a coin flip, not a cache.

Worse, `_CICD_CACHE` is a **plain `TTLCache`, not a `SingleFlightTTL`**. The miss check (`portal_routes.py:1998`) and the store (`portal_routes.py:2247`) are separated by ~250 lines containing many `await`s. Under the single-threaded loop, N concurrent misses all pass the check before any of them stores → **all N run the full body**. That body is:

1. `gh run list --limit 100` — `wait_for(..., timeout=8.0)` (`portal_routes.py:2040`)
2. `gh api` actor lookup — `timeout=5.0` (`portal_routes.py:2085`)
3. `_sample_job_queue_waits(sample_ids)` (`portal_routes.py:2215`) → **~5 parallel `gh api .../jobs`** subprocesses, each `timeout=5.0`

**~7 `gh` subprocesses × N tabs, each burning a GitHub API round-trip, every 30s.** Two tabs = 14 subprocesses; the 8-runner gh pool is on the same box.

Fix, in order: (a) `_CICD_CACHE` → `_SingleFlightTTL` — this is exactly what `cache_helpers.py:9-13` was written for ("on a *miss*, N concurrent callers await ONE computation instead of each dogpiling"); (b) TTL 30 → **120s** (`gh run list` data ages in minutes, not seconds); (c) drop the client poll to 60s. The 58.9KB payload is a rounding error next to 5.35s of shell-outs — **fix latency, not bytes, here.**

---

### SingleFlightTTL coverage gap — the tool exists and is applied to the three cheapest endpoints

`grep` over `portal_routes.py`:

**Has single-flight (3):** `_LIVE_COMPOSITE` (5s, `:1640`), `_MEASUREMENT_HEALTH_CACHE` (30s, `:1652`), `_CRYPTO_FLYWHEEL_CACHE` (300s, `:1666`).

**Plain `TTLCache` — dogpile-able (10):** `_CICD_CACHE` (30s), `_CICD_RUN_CACHE` (60s), `_PRS_CACHE` (60s), `_PR_DETAIL_CACHE` (60s), `_RISK_SERIES_CACHE` (30s), `_NAV_CACHE` (10s), `_WORKLIST_CACHE` (30s), `_FESTINA_COHORT_CACHE` (3600s), `_AUDIT_SUMMARY_CACHE` (45s), `_FESTINA_WEIGHTS_CACHE` (300s).

**No cache at all:** `/api/portal/validator_progress`, `/api/portal/chatops/overview`, `/api/portal/tomorrow`.

The ranking by *harm* is dominated by cost-per-miss, not TTL: `_CICD_CACHE` (7 subprocesses/miss) and `_PRS_CACHE` (0.80s) are the only two that matter; `_NAV_CACHE` at 10s is a pure-CPU miss and is fine as-is. `chatops/overview` is uncached but only 36ms server-side — its problem is bytes, not compute. **Don't blanket-convert; convert `_CICD_CACHE` and `_PRS_CACHE`, and add `SingleFlightTTL` to `validator_progress`.**

### Perf savings, quantified

| endpoint | now | after | saving | change |
|---|---|---|---|---|
| `chatops/overview` | 809KB | ~230KB | **−72%** | project `lessons` detail/links to synthesis-only; cap `recent` at 200 + honest `expired_24h` |
| `portfolio/nav` (curve) | 175KB | ~20KB | **−89%** | 2-field point, epoch ts |
| `portal/live` composite | 218KB | ~48KB | **−78%** | inherited from nav (`portal_routes.py:8730` passes `curve=True`) |
| `pulse` boot + each 30s poll | 175KB | 1KB | **−99%** | `&curve=false` — pulse reads no curve |
| `risk/series` | 211KB | ~90KB | **−57%** | encoding only; already downsampled |
| `validator_progress` | 2.87s, loop-blocking | <0.1s | **−97%** | `settled_since=` + `to_thread` + TTL |
| `cicd` | 5.35s × N tabs | 5.35s × 1 / 120s | **−~90% of gh calls** | `SingleFlightTTL` + TTL 120s |

**Could not determine:** the real wire sizes (`_index.tsv` bytes vs my `json.dumps` re-serialization differ by ~6% on `chatops/overview` — 809,169 vs 862,812 — presumably separator whitespace). Percentages are sound; absolute KB are ±6%. Also could not determine whether gzip/br is on at the tunnel — if it is, the JSON-shape wins compress well and the *ratios* hold, but the absolute savings shrink. That should be checked before anyone prices the nav fix.

---

## Part 2 — TOOLING

### The root cause: **quick-win #06 broke the oracle**

The prior audit's fix #06 was *"skeleton loaders — end the 5-9s blank LOADING."* The audit's settle predicate (`dashboard_visual_audit.py:592-599`) is:

```js
const t = r.innerText || '';
if (t.startsWith('Loading {page_name}')) return false;
return t.length > 100;
```

That predicate was **correct when written**: `navigate()` set `page-root` to the literal text `"Loading <page>…"`, so `startsWith('Loading …') === false && length > 100` genuinely meant "data rendered."

Wave-0 replaced that text with `.page-skeleton` shimmer divs (`portal.css:826-836`) and per-mount `.skeleton` bars (`portal.js:1387-1401`). A skeleton has **no text**. Meanwhile the page fragment's static chrome — e.g. `chatops.html:127` `<div class="pu-eyebrow">8 · Cross-side lessons <span class="note">— mac sessions · gmk routines · auto:* · synthesis, last 7d</span></div>` — lands with `innerHTML = fragment`, **instantly**. So the moment the fragment mounts, `t.length` is in the thousands with **zero XHRs resolved**, and both clauses pass.

**The remedy for the blank-LOADING complaint is precisely what defeated the detector of blank LOADING.** Nobody could see this from a single page. This is the mechanism by which a dead panel shipped silently.

The other two defects compound it:
- `dashboard_visual_audit.py:609` — `page.wait_for_load_state("networkidle", timeout=2000)` — **hardcoded 2000**, ignoring `--settle-ms` (default 4000, `:993`). So the effective XHR budget is 2000+250ms regardless of the flag the operator sets.
- `dashboard_visual_audit.py:610-611` — `except PlaywrightError: pass` — a networkidle timeout, i.e. *"XHRs were still in flight when I screenshotted,"* is **discarded**. The comment calls it "Best-effort."

Net: **any page with an endpoint slower than ~2.25s is captured mid-load and graded `ok`.** Against the measured latencies (`cicd` 5.35s, `validator_progress` 2.87s, `live` 1.03s), that is not hypothetical.

### The evidence that it fired

`paper-trading.detail.json`: `visible_chars: 1211`, `page_errors: 0`, `assertions_run: 0`. `paper-trading.txt` after the correct re-capture: **5,960 bytes**. The audit captured **~20% of the page**, all 8 panels on `loading…`, and `PageResult.severity()` (`:254-277`) returned **`ok`** — because `ok` is defined as the *absence* of errors, and `visible_chars < 200` (`:275`) is the only content floor, which 1211 clears by 6×.

### `severity()` is a pure negative-evidence oracle

Reading `dashboard_visual_audit.py:254-277`, `ok` is returned when: not skipped, no page errors, ≤2 XHR 4xx/5xx, no network failures, **no assertion failures**, and `visible_chars ≥ 200`.

The load-bearing hole: **`if self.assertion_failures: return "warn"` — a page with zero declared assertions can never have assertion failures.** "No assertions declared" and "all assertions pass" are the same state. `assertions_run` is recorded in `to_dict()` and never consulted by `severity()`.

Measured across all 23 `.detail.json` files: **18 assertions total, over 9 pages. 14 pages run zero.** Every one of those 14 is structurally ineligible for anything but `ok`.

### The config has already silently rotted once

`configs/dashboard_visual_assertions.yml` has an `architect:` block. `_discover_pages()` (`:97-124`) globs `static/portal/pages/*.html`, which yields `… settings sports strategies synthesis tomorrow` — **there is no `architect` page.** It was renamed to `synthesis` in #1062/#1068; CLAUDE.md even records "*Renaming a page slug means updating file-stem tooling too*." The assertion block wasn't updated, and **nothing failed** — the YAML key just stops matching and its checks silently stop running. `synthesis.detail.json` confirms: `assertions_run: 0`, `severity: ok`, `load_time_ms: 5949`.

That's the mandate's "13 of 23" figure — it's actually **14**, and synthesis is the 14th *because of this exact orphaning*. The tooling that was supposed to catch forgot-to-rewire has itself been forgotten-to-rewire, undetected.

### Most of the 9 "covered" pages aren't covered either

Every assertion outside `live` / `strategies` / `risk` is skeleton-satisfiable by construction:

```yaml
markets:  - selector: "[id=page-root]"   min_chars: 100
audit:    - selector: "[id=page-root]"   min_chars: 100
settings: - selector: "[id=page-root]"   min_chars: 100
chatops:  - selector: "[id=page-root]"   min_chars: 200
models:   - selector: "[id=page-root] table tbody tr, [id=page-root] [class*=model]"  min_count: 1
festina:  - selector: "[id=page-root] .page-title, [id=page-root] [class*=festina]"   min_count: 1
```

`min_chars: 100` on `#page-root` is *the settle predicate again*, restated as an assertion. `[class*=festina]` matches the static fragment's own containers. The YAML's own header even names them "smoke checks."

`live`'s six are honest about it: four of six assert the **mount** (`[id=live-money]`, `[id=live-traders-mount]`, `[id=live-risk-gates]`, `[id=live-heartbeats]`) with `min_count: 1`, and the comment (`:27-31`) explains why — *"a min_chars check there flaps under the audit's synthetic env"*. **The flake was real and the response was to assert something that can't fail.** That's the wrong trade: the flake was caused by the broken settle predicate, so the correct order is *fix settle first, then assert content*.

Only `strategies` (`tbody tr min_count: 5`, `.pill.halted, .pill.armed min_count: 5`) and `risk` (`min_count: 3`/`4` on rendered rows/pills) are defeated by a skeleton. **2 of 23 pages have a real oracle.**

---

### The fix

**1. Settle predicate — assert terminal state, not text length.**

`App.renderLoading` is the *only* in-flight marker and it is unambiguous: `portal.js:1395-1396` sets `bar.className = "skeleton"`. The full-page loader is `.page-skeleton` (`portal.css:831`). Every terminal path clears it — real content, `renderEmpty` (`.empty-state > .icon + .title`, `:1407`), `renderError` (`.error-state`, `:1425`) all go through `replaceChildren`. So:

```js
() => {
  const r = document.getElementById('page-root');
  if (!r) return false;
  if (r.innerText.startsWith('Loading ')) return false;
  // No mount may still be in-flight. .skeleton is App.renderLoading's marker;
  // .page-skeleton is navigate()'s. Both are cleared by replaceChildren on
  // EVERY terminal path (content | renderEmpty | renderError).
  return r.querySelectorAll('.skeleton, .page-skeleton').length === 0;
}
```

This cannot pass on a skeleton **by construction**, and it cannot false-fail on a legitimate empty or error state. Critically it also does not false-fail on genuine lazy content: `chatops.html`'s 7 `(loading…)` strings are digest bodies inside collapsed `<details>` (`data-digest-file="operator_brief_…"`), deliberately deferred until expand — a naive text scan for "loading" would red-flag a *correct* page, this predicate does not.

**2. `networkidle` must honor `--settle-ms` and must not be swallowed.**

```python
try:
    page.wait_for_load_state("networkidle", timeout=settle_ms)
except PlaywrightError:
    result.page_errors.append(
        f"XHRs still in flight at {settle_ms}ms — capture is mid-load, not settled"
    )
```

`_is_refusal_artifact` / `classify_page_detail` (`:185-226`) will route this correctly: a genuine hang → `error`; a refusal-driven one → `incomplete`. **A mid-load capture must never be able to reach `ok`.** Raise the default `--settle-ms` from 4000 to at least **8000** — `cicd` alone spends 5.35s server-side, and `positions.detail.json` already shows `load_time_ms: 6884`.

**3. Redefine `ok` as positive evidence.** Add a fourth state to `severity()` and to `SEVERITY_RANK` (`:774`):

```python
SEVERITY_RANK = {"ok": 0, "unasserted": 1, "warn": 1, "error": 2, "skip": -1, "incomplete": -1}
```

`ok` requires **all** of:
- settle predicate satisfied (no skeletons at capture)
- `networkidle` reached within `settle_ms`
- **`assertions_run > 0`** ← the new gate
- `assertion_failures == []`
- no `.error-state` nodes in `#page-root` (currently invisible to the harness entirely — a panel that renders "Load failed" is graded `ok` today)

`assertions_run == 0` → **`unasserted`**, ranked equal to `warn`. This makes the 14 uncovered pages *visibly* uncovered instead of silently green, and it converts the coverage backlog from an aspiration into a ratchet.

**4. Config-drift guard — the `architect` bug must be a test failure.**

Add to `tests/unit/scripts/`, and to `just pre-push` beside `check_panes_against_routes.py`:

```python
def test_assertion_keys_are_real_pages():
    declared = set(yaml.safe_load(CFG.read_text())["pages"])
    assert declared <= set(_discover_pages())   # fails today on {"architect"}
```

Plus the ratchet: `assert len(_discover_pages() - declared) <= N`, with `N` decremented as pages land. Start `N = 14` today.

**5. Authoring rule — an assertion that a skeleton satisfies is a comment, not an assertion.**

Codify in the YAML header:
> *Every assertion must be **defeated by a skeleton**. Assert on a selector that only exists **after data lands** — `tbody tr`, a `.pu-state` carrying a verdict class, a `.pu-m .val`. `min_count: 1` on a mount `<div>` and `min_chars` on `#page-root` are settle checks, not assertions; the harness already does settle. If an assertion flakes, fix the settle predicate — do not weaken the assertion.*

### Coverage plan for the 14

The codebase has a clean convention: **`*-mount` ids** (`festina` 11, `chatops` 10, `paper-trading` 8, `tomorrow`/`live`/`cicd` 6 each…). The generic rule is one line per mount:

```yaml
<page>:
  - selector: "[id=<x>-mount] .empty-state, [id=<x>-mount] .error-state, [id=<x>-mount] table tbody tr, [id=<x>-mount] .pu-pill"
    min_count: 1
    label: "<x> reached a terminal state (rows | explicit empty | explicit error)"
```

That is machine-generatable from `grep -o 'id="[a-z0-9-]*-mount"'` and asserts *terminal state*, which is the honest floor: it distinguishes "rendered" from "still spinning" without asserting *which* data, so it cannot flake on an off-season domain or a legitimately empty book.

Then hand-write **one content assertion per page** on the panel that must never be empty:

| page | mounts | content assertion |
|---|---|---|
| `pulse` | 0 | `#pulse-root .pu-m .val` `min_count: 3` — the three money tiles (`pulse.html:206-212`) |
| `paper-trading` | 8 | `[id=paper-trading-books-mount] tbody tr` `min_count: 5` — 16 books in prod |
| `positions` | 1 | `[id=pos-accounts-mount] tbody tr` `min_count: 1` (`load_time_ms: 6884` — the likeliest re-offender) |
| `cicd` | 6 | `[data-widget-id=cicd-runner-grid] [id=cicd-runner-grid-mount] > *` `min_count: 8` — the 8-runner pool |
| `tomorrow` | 6 | `[id=tomorrow-domains-mount] tbody tr` `min_count: 7` — 7 domains |
| `recommendations` | 1 | `[id=rec-worklist-mount] tbody tr` `min_count: 1` |
| `synthesis` | 4 | rename the `architect:` key; then a real row check |
| `futures`, `promotion`, `alpha-health`, `paper-soak`, `risk-lens`, `prs`, `sports` | 0-5 | generic terminal-state rule per mount |

And **retrofit the 9 "covered" pages** — the `min_chars: 100` entries on `markets`/`audit`/`settings`/`chatops` and the four mount-only checks on `live` should be replaced with content checks *once step 1 lands*, since the flake they were written around (`assertions.yml:27-31`) is a symptom of the broken settle predicate.

### Sequencing (this matters)

**Fix the settle predicate and `networkidle` FIRST.** If you tighten assertions before settle is honest, you'll get a flood of real-looking failures that are harness artifacts, and the documented institutional response to that (`assertions.yml:27-31`) is to weaken the assertion — which is how the mount-only checks got written in the first place. Settle → severity → drift guard → assertions. In that order the harness gets strictly more truthful at every step.

### What I could not determine

- Whether `--settle-ms` was ever raised in the cron invocation (I only have the argparse default of 4000 and the hardcoded 2000 that overrides it anyway; I did not read `dashboard_visual_audit`'s systemd unit).
- Whether the 23 `.detail.json` files in the evidence set were produced by the shipped script or a patched one — `paper-trading.detail.json` shows `visible_chars: 1211` against a 5,960-byte re-captured `.txt`, which is consistent with the *original broken* run, while every captured DOM shows `skeleton=0`. The two are in tension. It does not change any conclusion (the code at `9d021b84` has all three defects regardless), but the per-page `load_time_ms` figures may be from a mixed batch and shouldn't be trusted to 3 significant figures.
- Whether compression is enabled on the tunnel — see the perf caveat above.