# Atomic byte-to-pixel trace — Live page first pane (Operator Worklist)

**Date:** 2026-05-04
**Scope:** Just the first widget on `live.html` (`data-widget-id="live-worklist"`, lines 4-10).
**Method:** Source-read + simulated render via `scripts/trace_worklist.py` + live curl.

The worklist is the first thing the operator sees on the production dashboard.
It is supposed to answer "what should I do today?" by aggregating five
sources into one ranked list. Every other widget on the page can be wrong
and the operator can recover; if THIS widget is wrong, the operator either
acts on a phantom problem or misses a real one.

---

## End-to-end map

```
DOM                          live.html:4-10
  ↓ (App.fetchJSON)
JS                           live.html:174-235  bootWorklist()
  ↓ (HTTP GET)
Route                        portal_routes.py:2251  api_portal_worklist
  ↓ (5 sub-sources)
  ├─ halts:        reader.read_risk_state()  →  paper_*_state.json + data/kill_switches/*.halted
  ├─ recs:         RecommendationQueue().pending()  →  data/recommendations/recommendations.jsonl
  ├─ anomalies:    LessonsStore().list_recent(kinds=['anomaly'], days=1)  →  PG  lessons table
  ├─ cohorts:      raw SQL: festina_runs, festina_source_stats  →  PG
  └─ services:     reader.read_process_health()  →  paper_*_state.json (ONLY)
                   ├ key='services'         ← ROUTE READS
                   └ returns {'processes':...}    ← READER EMITS         ← BUG #1
  ↓ (sort × 3)
{items: [...], n_items, n_high}
  ↓ (JS render)
  ├─ items.length === 0  → "all clear — nothing needs your attention"
  └─ items.slice(0, 10)  → for each: borderColor[severity] + emoji[kind]
                          + escapeHtml(summary) + button(action, link)
                          + ts.slice(11,16)+'Z' chip
     items.slice(10)     → <details>...</details>  (NO action buttons)   ← BUG #6
```

---

## Field coverage — JS-required vs route-emitted

The JS reads exactly these top-level keys: `items`, `n_high` (lines 180, 183).
Plus `n_items` is emitted but **never read**.

Per-item, JS reads: `severity`, `kind`, `summary`, `action`, `link`, `ts`.
The route emits all 6 plus the per-source extras `request_id` and `lesson_id`
that are **never read by the JS**.

```
Per-item field          severity  kind  summary  action  link  ts
─────────────────────────────────────────────────────────────────
halt                       ✓       ✓      ✓       ✓     ✓    ✗ (always None)        BUG #2
recommendation             ✓       ✓      ✓       ✓     ✓    ✓ (str(created) fallback)  BUG #3
anomaly                    ✓       ✓      ✓ (140) ✓     ✓    ✓
festina cohort             ✓       ✓      ✓       ✓     ✓    ✓
service_failure            (never emitted — see BUG #1)
```

---

## Bugs ranked

### BUG #1 — CRITICAL: "Failing services" branch is permanently dead

**Where:** `portal_routes.py:2398-2403`

```python
health = reader.read_process_health()
failed = [
    p for p in (health.get("services") or [])             # ← reads "services"
    if p.get("active_state") == "failed" or p.get("sub_state") == "failed"
]
```

**What's wrong:**
1. `read_process_health()` returns `{"processes": [...]}` — there is no
   `services` key. `health.get("services") or []` is **always `[]`**.
2. Even if the key were corrected to `"processes"`, the per-entry shape is
   `{label, domain, state_age_s, alive, pid}` — there are **no `active_state`
   or `sub_state` fields**. The fields the route filters on come from
   `systemctl show --property=ActiveState,SubState` and only exist in
   `src/sibyl/research/service_failure_digest.py:97-100`'s `ServiceFailure`
   dataclass.
3. The digest module that **does** produce `active_state` writes to a PG
   `research_queue` table, not to a JSON file the route can read.

**Effect:** every promised "service_failure" item the operator might see has
been dead since this code shipped. The third-most-load-bearing assertion of
the worklist's docstring is non-functional. No test catches this because
the existing tests only check shape, not field semantics under each branch.

**Fix:** either (a) shell out to `systemctl --failed --output=json` directly
in the route (cheap, ~50 LOC), (b) rebuild `read_process_health` to actually
probe systemd and emit `active_state`/`sub_state`, or (c) query the
`research_queue` table for `service_failure` tickets and surface those.
Pick (c) — it dovetails with the existing `service_failure_digest` producer
and avoids duplicating systemctl shell-outs.

### BUG #2 — HIGH: Halt items always emit `ts: None`

**Where:** `portal_routes.py:2294`

The route iterates active halts, where each halt entry **already carries**
`halted_at` (line 778-779 of `ops_dashboard.py`'s `read_risk_state`). The
worklist route literally throws this away by hardcoding `"ts": None`.

**Effect:** the JS-side timestamp chip (`ts.slice(11,16) + 'Z'`) never
renders for halts. The operator looks at the worklist, sees "Crypto
halted" with no time context, and can't tell whether it tripped 5 seconds
ago or yesterday morning. With multiple halts, can't sort by recency
mentally.

**Fix:** change line 2294 from `"ts": None` to `"ts": k.get("halted_at")`.
One-line change.

### BUG #3 — MEDIUM: Recommendation `ts` fallback can produce non-ISO strings

**Where:** `portal_routes.py:2322-2326`

```python
"ts": (
    created.isoformat()
    if hasattr(created, "isoformat")
    else (str(created) if created else None)
)
```

The fallback `str(created)` runs whenever `created_at` was loaded as a raw
string (not a datetime). The JS at line 209 of live.html does
`item.ts.slice(11, 16)` assuming ISO8601 `YYYY-MM-DDTHH:MM:SS...`. If the
fallback path produces e.g. `"2026-04-25 12:02:56"` (space instead of T),
`slice(11, 16)` returns `"2:02:"` — garbage characters. If it produces
something shorter than 16 chars, slice returns a partial string.

The trace script's render simulation already detects this case and
emits `[BAD-TS '...']` — but the live JS just renders the garbage.

**Fix:** in JS, parse with `new Date(item.ts)` and format defensively. In
route, drop the `str(created)` fallback and emit `None` when not a
datetime.

### BUG #4 — MEDIUM: Triple-sort dead code

**Where:** `portal_routes.py:2422-2448`

The route sorts the same list three times (lines 2423, 2439, 2443). The
first sort's comment block (lines 2428-2432) talks about a "reverse-string
trick" that doesn't exist anywhere in the function. The first sort's
output is overwritten by the second + third. The intent is "stable sort
by severity desc, then ts desc within band" — that's two sorts, not three.

**Already flagged in W3 audit (2026-05-02).** Not yet fixed.

**Fix:** delete lines 2423-2435. Keep 2439-2448. Result is identical.

### BUG #5 — MEDIUM: Click handler drops `#fragment`

**Where:** `live.html:227`

```javascript
const [page] = link.split("#");
if (page) App.navigate(page);
```

The recommendation source emits `link: f"live#rec-{rid}"`. The JS splits
on `#` and discards the fragment. The operator clicks "approve" expecting
to be scrolled to the rec; instead they land on `/live` at the top.

**Fix:** preserve fragment via `App.navigate(link)` (assuming navigate
handles fragments) or pass the rid through a separate `data-` attribute
and scroll after navigation completes.

### BUG #6 — LOW: Hidden items lose their action buttons

**Where:** `live.html:212-220`

Items 11..N render inside `<details>` with NO action button block. The
operator opens the collapsed list, sees a halt, but can't click "clear"
without scrolling back to the top-10 (which won't show the same item).

**Fix:** unify the visible + hidden render path — both should include
the action button column.

### BUG #7 — LOW: Anomaly summary truncated to 140 chars without indicator

**Where:** `portal_routes.py:2352`

```python
"summary": summary[:140],
```

The JS shows the truncated text with no ellipsis or "show more" affordance.
The operator may not realize the line was cut.

**Fix:** route emits both `summary` (full) and `summary_short` (truncated
with `…` suffix), JS renders the short one inline + tooltip with full.

### BUG #8 — LOW: No DI seam for `RecommendationQueue`

**Where:** `portal_routes.py:2304`

`RecommendationQueue()` is constructed with no arguments inside the route
handler. `DEFAULT_QUEUE_DIR` resolves at module-import time via env var or
walking up to `pyproject.toml`. Tests that want to seed a fixture queue
must monkey-patch the constructor — clumsy. Same DI-seam pattern flaw the
W3 audit flagged for `ChatActions`.

**Fix:** factor `RecommendationQueue` into the dashboard reader or into
`create_app`'s closure so tests can inject a queue rooted at the fixture.

### BUG #9 — INFO: Route emits `n_items` and `request_id`/`lesson_id` that JS ignores

**Where:** `portal_routes.py:2452, 2327, 2356`

Dead-output bytes the front end never reads. Not a bug per se, but suggests
the contract drifted. Either the JS should USE `request_id` for scroll
targeting (which would partly fix BUG #5) or these fields should be
dropped.

---

## Production state observation (not a bug; degraded function)

The local trace script confirms the **recommendation source emits zero
items because every record in `data/recommendations/recommendations.jsonl`
has `expires_at` ≤ 9 days ago**. They auto-expire via `current_state()`
(recommendations.py:198-206). The worklist's "approve recommendations"
branch is silent on production today, not because of code, but because
the upstream producer hasn't written a fresh row in over a week. The
worklist's value is reduced from 5 sources to ~3 (halts, anomalies, festina
cohorts) until the producer is healthy.

Worth investigating separately — the operator needs to know whether this
is intentional (no candidates worth recommending right now) or a stuck
producer.

---

## Verified working

These are the parts that DO trace cleanly byte → pixel:

* **Empty state** (`items.length === 0`): "all clear" message renders correctly.
* **Halt source**: paper_state + halt file → `list_active_halts` (single source
  of truth, fixed in audit 1c97c114) → `kill_switches[]` → route emits
  6/6 fields → JS rendering gets red border + STOP icon + escaped summary
  + "clear" button. End-to-end working.
* **Severity sort invariant**: high items always precede medium/low (after
  the eventual fix for BUG #4 — the third sort is correct on its own).
* **`escapeHtml` of operator-visible fields**: post-Phase-E (commit
  `dfdc5251`), `App.escapeHtml(item.summary)` and `App.escapeHtml(item.action)`
  block stored XSS via this widget.
* **Auth gate**: `unauth_client` returns 401 (existing test pins this).

---

## Suggested fix sequence

1. **One-liner Halt `ts` fix** (BUG #2). Real visibility win, zero risk.
2. **Delete the triple-sort dead code** (BUG #4). Cleanup + clarity.
3. **Wire `service_failure` from research_queue** (BUG #1). Restores a
   dead branch the docstring promises. Probably a 30-line change inside
   the route + a unit test.
4. **JS: preserve `#fragment` on action click + add scroll-into-view**
   (BUG #5). Small JS change.
5. **Defensive `ts` parsing in JS** (BUG #3). Replace `slice(11,16)` with
   a `new Date(...).toISOString().slice(11,16)` wrapper that returns ''
   on parse failure.
6. **Unify visible/hidden item rendering** (BUG #6). Refactor live.html
   render template so the action button block is shared.
7. (Lower priority) BUGS #7, #8, #9 — cleanups.

`scripts/trace_worklist.py` should ship alongside the fix as a
post-deploy smoke check; running it after each release verifies that all
five sources still flow byte → pixel.
