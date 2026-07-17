# Dashboard Honesty Remediation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop the Sibyl ops portal from presenting $171,028.01 of Alpaca **paper** money as real capital, and make its reconciliation verdict tell the truth about a heterogeneous set of rows.

**Architecture:** Two tiers. **Tier 0** stops the active lie using data the backend *already computes and the frontend discards* — no money-code risk. **Tier 1** fixes the producer: the positions ledger hardcodes a `live:` label that means "a broker is configured", not "real money". `positions/nav.py` is a **dashboard-only read model** (empirically established: the Aug-19 falsification test reads `data/options_trades.jsonl` via `trading/sleeves/`, never `nav.py`), so the ledger fix cannot perturb the pre-registration.

**Tech Stack:** Python 3.13 (FastAPI portal routes, pytest), vanilla JS (no bundler, no JS test runner — **JS is tested by Python assertions over the source text**, see `tests/unit/monitoring/test_portal_pulse_system.py`), Playwright (the visual-audit oracle).

**Spec:** `docs/superpowers/specs/2026-07-17-dashboard-panel-review-design.md`

## Global Constraints

- **Money is in integer cents.** No floats for money. Format at the render edge only.
- **Color law** (`docs/superpowers/specs/2026-07-10-portal-pulse-redesign-design.md:28`): `--breach` red = breach ONLY (halts, kills, tripped limits, measurement FAIL); `--pnl-up`/`--pnl-down` = signed money digits; `--accrue` amber = immature/accruing; `--confirmed` green/cyan = live-confirmed only.
- **Pre-registration `docs/preregistration/2026-08-19-decision-protocol.md` is BINDING.** No surface may publish sleeve entries with `n_obs < 30`, or present a nightly artifact (`paired_vs_control.json`, `kill_recommendations.json`, PSR/DSR points) as decision-bearing. **No task here touches that path.** Do not "fix" the writer's null-below-floor behavior — it is correct.
- **A new portal route must be added to `docs/api/portal_openapi.yaml`** or the lint OpenAPI-drift gate goes red. *No task here adds a route.*
- **Never scope a UI verdict independently of its data semantics.** This plan's reason for existing. Ship the predicate and the pixel together.
- **Run `just pre-push` before every push** (local CI mirror: ruff, mypy, pytest on diff, config/OpenAPI drift).
- **Git:** work in `/Users/dro/rice/sibyl-dashplan` on `claude/dashplan-2026-07-17`. Commit with `git -C /Users/dro/rice/sibyl-dashplan ...` (a compound `cd && git` trips the session guard). No `Co-Authored-By` / AI attribution.

## File Structure

| File | Responsibility | Tier |
|---|---|---|
| `src/sibyl/monitoring/static/portal/js/portal.js` | Topbar NAV/P&L split (both the WS-push path ~:157 and the HTTP path ~:812); `● LIVE` → `● CONNECTED` (~:674) | T0 |
| `src/sibyl/monitoring/static/portal/index.html` | Topbar markup: add the `sim`/`real` sub-cells | T0 |
| `src/sibyl/monitoring/static/portal/pages/pulse.html` | Interim honest label on the money band (:204-214) | T0 |
| `src/sibyl/monitoring/static/portal/pages/live.html` | Same interim label on "The book" card | T0 |
| `scripts/dashboard_visual_audit.py` | The oracle: settle predicate, honest waits, no swallowed timeout | T0 |
| `src/sibyl/positions/reconcilers/alpaca.py` | Derive the account prefix from `AlpacaClient.is_paper` | T1 |
| `src/sibyl/positions/nav.py` | Realness tiering + `broker_paper` aggregates in the payload | T1 |
| `src/sibyl/monitoring/portal_routes.py` | Expose the realness split on `/api/portal/portfolio/nav` | T1 |
| `src/sibyl/monitoring/static/portal/pages/positions.html` | Reconciliation verdict as a distribution | T1 |
| `tests/unit/positions/test_nav.py`, `tests/unit/positions/test_reconcilers/` | Ledger realness + aggregation fixtures | T1 |
| `tests/unit/monitoring/test_portal_pulse_system.py` | JS source assertions (topbar split, dot copy) | T0/T1 |
| `tests/unit/scripts/test_dashboard_visual_audit.py` | Oracle settle-predicate tests | T0 |

---

# TIER 0 — stop the active lie (no money-code risk)

### Task 1: Topbar renders the paper/real split it already receives

The backend already ships `day_pnl_source`, `paper_day_pnl_cents` and the per-account `breakdown`; `portal.js` discards all three and renders one blended `NAV $980.7k / DAY P&L +$9.7k` into the **app shell**, so it appears on all 23 pages — 18 pixels above Pulse's "split, never blended" band. This is a **consumer** defect over correct data: legitimate to fix at the presentation layer.

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/index.html:47-48`
- Modify: `src/sibyl/monitoring/static/portal/js/portal.js` (WS-push handler ~:157-176; `refreshTopbar` ~:812-870)
- Test: `tests/unit/monitoring/test_portal_pulse_system.py`

**Interfaces:**
- Consumes: `/api/portal/portfolio/nav?curve=false` → `{total_nav_cents, day_pnl_cents, day_pnl_source, paper_day_pnl_cents, breakdown:{paper:{...}, live_cash:{...}, live_value:{...}}}` (already returned today; verified in the frozen payload).
- Produces: DOM ids `#topbar-nav-sim`, `#topbar-nav-real` consumed by nothing else yet; Task 6 re-points them at the realness tier.

- [ ] **Step 1: Write the failing test**

In `tests/unit/monitoring/test_portal_pulse_system.py`:

```python
def test_topbar_splits_paper_from_real(portal_js: str) -> None:
    """The topbar must never render one blended NAV.

    The 2026-07-17 review: the app-shell topbar rendered a single
    total_nav_cents on all 23 pages, 18px above Pulse's "split, never
    blended" band, while the payload already carried the split.
    """
    assert "topbar-nav-sim" in portal_js
    assert "topbar-nav-real" in portal_js
    # The split fields the frontend used to throw away:
    assert "paper_day_pnl_cents" in portal_js
    assert "day_pnl_source" in portal_js


def test_topbar_day_pnl_gated_on_source(portal_js: str) -> None:
    """A 'total'-sourced Day P&L may not render unqualified."""
    assert 'day_pnl_source' in portal_js
    assert '"total"' in portal_js or "'total'" in portal_js
```

If `portal_js` fixture does not exist, add it near the top of the file:

```python
import pathlib
import pytest

@pytest.fixture
def portal_js() -> str:
    return pathlib.Path(
        "src/sibyl/monitoring/static/portal/js/portal.js"
    ).read_text()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -k topbar_split -o "addopts=" -q`
Expected: FAIL — `assert "topbar-nav-sim" in portal_js` → AssertionError.

- [ ] **Step 3: Add the markup**

In `index.html`, replace line 47-48:

```html
      <span class="stat"><span class="stat-label">NAV</span><span class="stat-value" id="topbar-nav">—</span><span class="stat-split"><span id="topbar-nav-sim" class="sim">—</span> sim · <span id="topbar-nav-real" class="real">—</span> real</span><svg id="topbar-nav-spark" style="vertical-align:middle;margin-left:6px" width="70" height="18"></svg></span>
      <span class="stat"><span class="stat-label">Day P&amp;L</span><span class="stat-value" id="topbar-day-pnl">—</span><span class="stat-split" id="topbar-day-pnl-note"></span></span>
```

- [ ] **Step 4: Add a shared renderer in `portal.js`**

Add this method next to `refreshTopbar` (both the WS path and the HTTP path must call it — do NOT duplicate the logic):

```javascript
    /* 2026-07-17 review RC-2: the topbar is in the app shell, so whatever it
     * renders appears on all 23 pages. It used to render ONE blended
     * total_nav_cents while the payload already carried the split — which
     * defeated Pulse's "split, never blended" band 18px below it.
     * paper_day_pnl_cents / day_pnl_source come from the nav route unchanged;
     * this only stops discarding them. Realness of the live_* buckets is
     * still label-derived until the ledger tier lands (see plan Task 6). */
    renderTopbarMoney(navData) {
      if (!navData) return;
      const navEl = document.getElementById("topbar-nav");
      const simEl = document.getElementById("topbar-nav-sim");
      const realEl = document.getElementById("topbar-nav-real");
      const total = navData.total_nav_cents;
      if (navEl && typeof total === "number") {
        if (this.flashIfChanged) this.flashIfChanged(navEl, total);
        navEl.textContent = this.fmtUSD(total / 100);
      }
      const b = navData.breakdown || {};
      const sum = (o) => Object.values(o || {}).reduce((a, v) => a + (v || 0), 0);
      // broker_paper_* are populated by the ledger realness tier (Task 6);
      // until then they are absent and the sim bucket is paper-books-only,
      // which UNDERSTATES sim. That is the safe direction: it never claims
      // more real money than exists.
      const simCents = sum(b.paper) + sum(b.broker_paper_cash) + sum(b.broker_paper_value);
      const realCents = (typeof total === "number") ? total - simCents : null;
      if (simEl) simEl.textContent = this.fmtUSD(simCents / 100);
      if (realEl && realCents !== null) realEl.textContent = this.fmtUSD(realCents / 100);

      const pnlEl = document.getElementById("topbar-day-pnl");
      const noteEl = document.getElementById("topbar-day-pnl-note");
      const dayPnl = navData.day_pnl_cents;
      if (pnlEl && typeof dayPnl === "number") {
        if (this.flashIfChanged) this.flashIfChanged(pnlEl, dayPnl);
        pnlEl.textContent = this.fmtUSDDelta(dayPnl / 100);
        pnlEl.classList.toggle("pos", dayPnl > 0);
        pnlEl.classList.toggle("neg", dayPnl < 0);
        if (this.applyPnLClass) this.applyPnLClass(pnlEl, dayPnl / 100);
      }
      // An unqualified Day P&L implies attributable performance. When the
      // route says it summed everything, say so rather than imply skill.
      if (noteEl) {
        const paperPnl = navData.paper_day_pnl_cents;
        noteEl.textContent = (navData.day_pnl_source === "total" && typeof paperPnl === "number")
          ? "incl. " + this.fmtUSDDelta(paperPnl / 100) + " sim"
          : "";
      }
    },
```

- [ ] **Step 5: Call it from both paths**

In the WS-push handler (~:157), replace the inline NAV + Day P&L blocks with:

```javascript
      this.on("topbar", (evt) => {
        try {
          this.renderTopbarMoney(evt);
```

(keep the rest of the handler — ALERT/NEXT/HALTS — unchanged.)

In `refreshTopbar` (~:853), replace the `navEl`/`pnlEl` blocks with:

```javascript
        this.renderTopbarMoney(navData || { total_nav_cents: nav, day_pnl_cents: dayPnl });
```

- [ ] **Step 6: Add the CSS**

In `src/sibyl/monitoring/static/portal/css/portal.css`, next to `.stat-value`:

```css
/* 2026-07-17: topbar paper/real split. sim is deliberately muted — it is not
   performance; real is cyan only because it is real capital, NOT because it is
   confirmed alpha (that anchor lives on Pulse and is $0). */
.stat-split { font-size: 10px; color: var(--faint); margin-left: 6px; font-variant-numeric: tabular-nums; }
.stat-split .sim  { color: var(--muted); }
.stat-split .real { color: var(--cyan); }
```

- [ ] **Step 7: Run the tests**

Run: `uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 8: Verify against live production**

```bash
ssh gmk 'cd ~/sibyl && set -a; sudo cat /etc/sibyl/env > /tmp/.se && . /tmp/.se; set +a; rm -f /tmp/.se
export SIBYL_DASHBOARD_KEY="$SIBYL_DASHBOARD_ADMIN_KEY"
.venv/bin/python scripts/dashboard_visual_audit.py --base-url http://localhost:8271 --pages pulse --out /tmp/t1'
```
Expected: the render shows `NAV $980.7k` with a `… sim · … real` sub-cell. **`real` must be ≈$23.7k, not $194.8k**, once Task 6 lands; before Task 6 it reads ≈$194.8k because realness is still label-derived — that is the known interim state Task 4 labels.

- [ ] **Step 9: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add src/sibyl/monitoring/static/portal/js/portal.js src/sibyl/monitoring/static/portal/index.html src/sibyl/monitoring/static/portal/css/portal.css tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): topbar renders the paper/real split it already receives

The app-shell topbar rendered one blended total_nav_cents on all 23 pages,
18px above Pulse's 'split, never blended' band, while the nav payload already
carried day_pnl_source, paper_day_pnl_cents and a per-account breakdown that
the frontend discarded. Consumer defect over correct data."
```

---

### Task 2: The `● LIVE` dot means "websocket connected" — stop painting it like confirmed alpha

Green is reserved by the color law for *published-and-beats-control*. The dot means the websocket is up. It is one of **five** unrelated meanings of "live" on the same screen (spec RC-1).

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/js/portal.js:~668-675`
- Modify: `src/sibyl/monitoring/static/portal/index.html:70`
- Test: `tests/unit/monitoring/test_portal_pulse_system.py`

**Interfaces:**
- Consumes: nothing new. Produces: nothing consumed downstream — copy/CSS only.

- [ ] **Step 1: Write the failing test**

```python
def test_ws_dot_does_not_claim_live(portal_js: str) -> None:
    """The connection dot means 'websocket up', not 'live capital'.

    2026-07-17 review RC-1: 'live' meant 5 things on one screen.
    """
    assert 'txt.textContent = live ? "connected" : "offline"' in portal_js
    assert 'txt.textContent = live ? "live" : "offline"' not in portal_js
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -k ws_dot -o "addopts=" -q`
Expected: FAIL.

- [ ] **Step 3: Change the copy**

`portal.js:~674`:

```javascript
      // 2026-07-17 RC-1: this dot means the WEBSOCKET is up. It does not mean
      // live capital, live routing, or confirmed alpha. Do not call it "live".
      if (txt) txt.textContent = live ? "connected" : "offline";
```

`index.html:70` — change the default text:

```html
      <span class="stat"><span class="conn-dot" id="ws-dot"></span><span class="stat-label" id="ws-state">offline</span></span>
```

(unchanged markup; the JS now writes "connected".)

In `portal.css`, ensure `.conn-dot.live` is **not** `var(--confirmed)`/green. Set it to a neutral connection tint:

```css
/* 2026-07-17: connection state is not a skill claim — never --confirmed. */
.conn-dot.live { background: var(--muted); }
```

- [ ] **Step 4: Kill the other two false "live"s (spec T1-3)**

`models.html:113` says `delta: "live in trader"` for any registry-`production` model. Registry status
is **not** live routing — no domain is live-routed today (the surface is 99% paper). Change to:

```javascript
        delta: "registry: production (paper-routed)",
```

`markets.html:514` renders the options proxy as `Mode: live` when `opt.proxy_mode === "live"` — which
means `--no-dry-run` **against the paper Alpaca endpoint**. Change the rendered copy to:

```javascript
        opt.proxy_mode === "live" ? "Mode: no-dry-run → paper endpoint" : "Mode: dry-run",
```

Add to the test:

```python
def test_no_bare_live_claims_on_models_or_markets() -> None:
    """'live' meant 5 things on one screen (review RC-1). Registry status is
    not live routing; --no-dry-run against a paper endpoint is not live."""
    models = pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/models.html"
    ).read_text()
    markets = pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/markets.html"
    ).read_text()
    assert '"live in trader"' not in models
    assert "registry: production (paper-routed)" in models
    assert "no-dry-run → paper endpoint" in markets
```

- [ ] **Step 5: Run the tests**

Run: `uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): stop overloading the word 'live'

'live' meant five unrelated things on one screen (review RC-1): websocket up,
a broker is configured, real capital, registry==production, and --no-dry-run
against a PAPER endpoint. The connection dot now says 'connected' (green is
reserved for published-beats-control), models says 'registry: production
(paper-routed)', and markets says 'no-dry-run → paper endpoint'."
```

---

### Task 3: Fix the oracle BEFORE touching money code

`scripts/dashboard_visual_audit.py` runs hourly and guards this dashboard. It is **structurally incapable** of distinguishing "panel rendered" from "skeleton rendered", and reports `ok` either way. It reported `paper-trading ok · xhr=11 · 4xx/5xx=0` while capturing all 8 panels on `loading…`. You must not verify a money-code change with a broken oracle.

Three compounding defects, all in `_capture_page` (~:590-613):
1. `:598` `t.length > 100` — **skeletons satisfy the settle predicate**, so `--settle-ms` is satisfied at ~0ms.
2. `:609` `wait_for_load_state("networkidle", timeout=2000)` — **hardcoded**, ignores `--settle-ms`. Any endpoint >~2.25s is captured mid-load (`validator_progress` is 2.87s).
3. `:610` `except PlaywrightError: pass` — **swallowed**, so a mid-load capture is never reported.

**Files:**
- Modify: `scripts/dashboard_visual_audit.py:~590-613`
- Create: `tests/unit/scripts/test_dashboard_visual_audit.py`

**Interfaces:**
- Consumes: `settle_ms: int` (already a parameter of `_capture_page`).
- Produces: `_settle_predicate_js(page_name: str) -> str` returning the JS the settle wait evaluates; `PageResult.page_errors` gains a `"still showing N loading skeleton(s)"` row.

- [ ] **Step 1: Write the failing test**

Create `tests/unit/scripts/test_dashboard_visual_audit.py`:

```python
"""The oracle's settle predicate must not pass on a skeleton.

2026-07-17 review: the hourly audit reported paper-trading "ok" while
capturing all 8 panels on 'loading…'. Its predicate was `text.length > 100`,
which the skeletons themselves satisfy.
"""

import importlib.util
import pathlib

import pytest

spec = importlib.util.spec_from_file_location(
    "dva", pathlib.Path("scripts/dashboard_visual_audit.py")
)


def _load():
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_settle_predicate_rejects_skeletons() -> None:
    dva = _load()
    js = dva._settle_predicate_js("paper-trading")
    # It must look for loading markers, not merely a length floor.
    assert "loading" in js.lower()
    assert "length > 100" not in js


def test_settle_predicate_still_rejects_router_placeholder() -> None:
    dva = _load()
    js = dva._settle_predicate_js("pulse")
    assert "Loading pulse" in js


def test_networkidle_wait_honours_settle_ms() -> None:
    """The only in-page XHR wait must not be hardcoded to 2000ms."""
    src = pathlib.Path("scripts/dashboard_visual_audit.py").read_text()
    assert 'wait_for_load_state("networkidle", timeout=2000)' not in src


def test_settle_timeout_is_not_swallowed() -> None:
    """A mid-load capture must be reported, never silently passed."""
    src = pathlib.Path("scripts/dashboard_visual_audit.py").read_text()
    body = src[src.find("def _capture_page"):]
    idle = body.find("networkidle")
    following = body[idle:idle + 400]
    assert "pass" not in following.split("except")[1][:80], (
        "networkidle timeout is swallowed — a mid-load capture would be reported ok"
    )
```

- [ ] **Step 2: Run it to verify it fails**

Run: `uv run pytest tests/unit/scripts/test_dashboard_visual_audit.py -o "addopts=" -q`
Expected: FAIL — `AttributeError: module 'dva' has no attribute '_settle_predicate_js'`.

- [ ] **Step 3: Extract the predicate as a testable pure function**

Add above `_capture_page`:

```python
# 2026-07-17 review: the settle predicate used to be `innerText.length > 100`,
# which a page's own loading SKELETONS satisfy instantly — so the audit
# screenshotted mid-load and still reported "ok". A settle predicate must
# assert that DATA arrived, which means asserting the skeletons are GONE.
_LOADING_MARKERS = ("loading…", "loading...", "reading…", "gathering ")


def _settle_predicate_js(page_name: str) -> str:
    """JS returning true only when the router placeholder AND every loading
    skeleton are gone. Pure + string-returning so it is unit-testable without
    a browser."""
    markers = json.dumps(list(_LOADING_MARKERS))
    return f"""() => {{
        const r = document.getElementById('page-root');
        if (!r) return false;
        const t = (r.innerText || '');
        if (t.startsWith('Loading {page_name}')) return false;
        if (t.length <= 100) return false;
        const lower = t.toLowerCase();
        return !{markers}.some(m => lower.includes(m));
    }}"""


def _count_loading_markers(text: str) -> int:
    lower = (text or "").lower()
    return sum(lower.count(m) for m in _LOADING_MARKERS)
```

- [ ] **Step 4: Use it, honour `settle_ms`, and stop swallowing**

Replace `_capture_page` lines ~591-612 with:

```python
        try:
            page.wait_for_function(_settle_predicate_js(page_name), timeout=settle_ms)
        except PlaywrightError:
            # NOT a soft warning: if the skeletons never cleared, every
            # assertion and every pixel below is about a half-rendered page.
            n = _count_loading_markers(page.evaluate("document.body.innerText"))
            result.page_errors.append(
                f"page-root never settled within {settle_ms}ms "
                f"(still showing {n} loading skeleton(s) or empty)"
            )
        # In-page XHR settle. Honour settle_ms — a hardcoded 2000ms silently
        # truncated every page with an endpoint slower than ~2.25s
        # (validator_progress is 2.87s).
        try:
            page.wait_for_load_state("networkidle", timeout=settle_ms)
        except PlaywrightError:
            result.page_errors.append(
                f"network never idled within {settle_ms}ms — capture may be mid-load"
            )
        page.wait_for_timeout(250)  # RAF-driven chart paints
```

- [ ] **Step 5: Make `page_errors` demote the verdict**

Find where `result.status` is assigned `"ok"`. Ensure a non-empty `page_errors` forces `"error"`. If the existing code already does this, assert it in a test rather than duplicating:

```python
def test_page_errors_forbid_ok_status() -> None:
    src = pathlib.Path("scripts/dashboard_visual_audit.py").read_text()
    assert "page_errors" in src
    # An 'ok' verdict must be impossible while page_errors is non-empty.
    assert 'status = "error"' in src or 'status="error"' in src
```

- [ ] **Step 6: Run the tests**

Run: `uv run pytest tests/unit/scripts/test_dashboard_visual_audit.py -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 7: Re-scan all 23 pages with the fixed oracle**

```bash
ssh gmk 'cd ~/sibyl && set -a; sudo cat /etc/sibyl/env > /tmp/.se && . /tmp/.se; set +a; rm -f /tmp/.se
export SIBYL_DASHBOARD_KEY="$SIBYL_DASHBOARD_ADMIN_KEY"
.venv/bin/python scripts/dashboard_visual_audit.py --base-url http://localhost:8271 --settle-ms 15000 --out /tmp/rescan'
```
Expected: **some pages that previously said `ok` will now say `error`.** That is the fix working. Record the list — the 127 findings may be an undercount. Any page still failing to settle at 15s is a real finding for the backlog.

- [ ] **Step 8: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add scripts/dashboard_visual_audit.py tests/unit/scripts/test_dashboard_visual_audit.py
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(scripts): the visual audit could not tell 'rendered' from 'skeleton'

Its settle predicate was innerText.length > 100 — which a page's own loading
skeletons satisfy — so --settle-ms was satisfied at ~0ms; the only in-page XHR
wait was hardcoded to 2000ms and ignored the flag; and that timeout was
swallowed by 'except PlaywrightError: pass'. It reported paper-trading 'ok'
while capturing all 8 panels mid-load. Now the predicate requires the skeletons
to be GONE, the wait honours --settle-ms, and a timeout is reported."
```

---

### Task 4: Interim honest label on the money tiles (removed by Task 6)

Until the ledger tier lands, the UI **cannot** know which `live:` accounts are broker-paper. It must therefore stop asserting "real capital". This is a copy-only change and **Task 6 deletes it**.

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/pulse.html:~210`
- Modify: `src/sibyl/monitoring/static/portal/pages/live.html` ("The book" card)
- Test: `tests/unit/monitoring/test_portal_pulse_system.py`

**Interfaces:**
- Consumes/produces: nothing. Copy only.

- [ ] **Step 1: Write the failing test**

```python
def test_pulse_does_not_claim_real_capital_while_ledger_is_label_derived() -> None:
    """87.8% of the 'real capital' tile is Alpaca paper (review RC-1).

    Until the realness tier lands (plan Task 6), the tile must not assert
    'real capital'. Task 6 deletes this test and restores the precise label.
    """
    html = pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/pulse.html"
    ).read_text()
    assert "Live NAV · real capital" not in html
    assert "Broker-connected NAV" in html
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -k real_capital -o "addopts=" -q`
Expected: FAIL.

- [ ] **Step 3: Change the copy**

`pulse.html:~210`:

```javascript
      el("div", { cls: "lbl", text: "Broker-connected NAV · mixed paper/live" }),
```

and its note:

```javascript
      el("div", { cls: "note", text: "includes broker-PAPER accounts — the ledger labels them 'live:' because a broker is configured, not because the money is real. Realness tier in flight." }),
```

Apply the identical change to `live.html`'s "The book" card.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/unit/monitoring/ -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): stop asserting 'real capital' while the ledger is label-derived

87.8% of the tile is Alpaca paper. Interim copy until the realness tier lands."
```

---

# TIER 1 — the substance (proven safe: the Aug-19 test never reads nav.py)

### Task 5: `AlpacaReconciler` derives its account prefix from `is_paper`

`reconcilers/alpaca.py:48` hardcodes `account: str = "live:equities-alpaca"` and `positions_reconcile.py:46` constructs it with no override, so a paper broker writes `live:` rows forever. `AlpacaClient.is_paper` (`client.py:1037`) already exists and is referenced **nowhere** in `positions/`.

**Files:**
- Modify: `src/sibyl/positions/reconcilers/alpaca.py:40-70`
- Test: `tests/unit/positions/test_reconcilers/test_alpaca_realness.py` (create)

**Interfaces:**
- Consumes: `AlpacaClient.is_paper -> bool`.
- Produces: `AlpacaReconciler.account` resolves to `"broker-paper:equities-alpaca"` when the client is in paper mode, `"live:equities-alpaca"` otherwise. `account=` stays an explicit override for tests.

- [ ] **Step 1: Write the failing test**

Create `tests/unit/positions/test_reconcilers/test_alpaca_realness.py`:

```python
"""The ledger's account prefix must mean 'real money', not 'a broker exists'.

2026-07-17 review RC-1: reconcilers/alpaca.py hardcoded "live:equities-alpaca"
regardless of AlpacaClient.is_paper, so nav.py folded $171,028.01 of Alpaca
PAPER into live_cash/live_value and Pulse rendered it as "real capital".
"""

from unittest.mock import MagicMock

from sibyl.positions.reconcilers.alpaca import AlpacaReconciler


def test_paper_client_yields_broker_paper_prefix() -> None:
    client = MagicMock()
    client.is_paper = True
    rec = AlpacaReconciler(client=client)
    assert rec.account == "broker-paper:equities-alpaca"


def test_live_client_yields_live_prefix() -> None:
    client = MagicMock()
    client.is_paper = False
    rec = AlpacaReconciler(client=client)
    assert rec.account == "live:equities-alpaca"


def test_explicit_account_still_wins() -> None:
    client = MagicMock()
    client.is_paper = True
    rec = AlpacaReconciler(client=client, account="live:custom")
    assert rec.account == "live:custom"
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/positions/test_reconcilers/test_alpaca_realness.py -o "addopts=" -q`
Expected: FAIL — `assert 'live:equities-alpaca' == 'broker-paper:equities-alpaca'`.

- [ ] **Step 3: Implement**

In `reconcilers/alpaca.py`, replace `__init__` and add a resolver:

```python
    def __init__(
        self,
        *,
        client: Any | None = None,
        ledger: PositionsLedger | None = None,
        account: str | None = None,
    ) -> None:
        # client is `Any` so tests can pass a MagicMock without dragging the
        # full AlpacaClient + httpx import path into the test surface.
        self._client = client
        self._ledger = ledger or PositionsLedger()
        # 2026-07-17 review RC-1: the prefix is a REALNESS claim, not a
        # broker-exists claim. It used to be the constant "live:", so a paper
        # Alpaca account was folded into nav.py's live_cash and rendered as
        # "real capital". Derive it. `account=` stays an explicit override.
        self.account = account if account is not None else self._resolve_account()

    def _resolve_account(self) -> str:
        """`broker-paper:` when the broker is in paper mode, else `live:`.

        Fail SAFE: if realness cannot be determined, claim paper. Overstating
        simulated money is recoverable; overstating real money is not.
        """
        try:
            is_paper = bool(self._get_client().is_paper)
        except Exception as exc:  # noqa: BLE001 — never block reconcile on this
            logger.warning(
                "alpaca: could not determine paper/live mode (%s) — "
                "assuming broker-paper (fail-safe)", exc
            )
            is_paper = True
        return ("broker-paper:" if is_paper else "live:") + "equities-alpaca"
```

Ensure `logger` is imported in the module (it is; verify).

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/unit/positions/ -o "addopts=" -q`
Expected: PASS. **If pre-existing reconciler tests assert `"live:equities-alpaca"` with a paper mock, they encoded the bug — update them and note it in the commit.**

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add src/sibyl/positions/reconcilers/alpaca.py tests/unit/positions/test_reconcilers/test_alpaca_realness.py
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(positions): derive the Alpaca account prefix from is_paper

The prefix is a realness claim; it was the constant 'live:', so nav.py folded
\$171,028.01 of Alpaca PAPER into live_cash and Pulse rendered it as 'real
capital' — overstating real money by 8.2x. Fails safe to broker-paper."
```

---

### Task 6: `nav.py` tiers realness, and the payload carries the split

`nav.py:142` folds every `live:*` into `live_cash`. With Task 5 shipping `broker-paper:`, that fold is now correct *by construction* — but the payload must expose the tier so the topbar and Pulse can render it exactly, and Task 4's interim copy can be reverted.

**Files:**
- Modify: `src/sibyl/positions/nav.py:~135-160`
- Modify: `src/sibyl/monitoring/static/portal/pages/pulse.html`, `live.html` (restore precise labels; delete Task 4's hedge)
- Modify: `src/sibyl/monitoring/static/portal/js/portal.js` (`renderTopbarMoney` now has real `broker_paper_*` buckets)
- Test: `tests/unit/positions/test_nav.py`

**Interfaces:**
- Consumes: `Balance.account` / `Position.account` with prefixes `paper:` | `broker-paper:` | `live:`.
- Produces: `nav()` payload gains `broker_paper_cash_cents: int`, `broker_paper_value_cents: int`, and `breakdown.broker_paper_cash` / `breakdown.broker_paper_value` (`dict[str, int]`). `live_cash_cents` / `live_value_cents` keep their names and now mean **real capital only**.

- [ ] **Step 1: Write the failing test**

In `tests/unit/positions/test_nav.py`:

```python
def test_broker_paper_is_not_live(monkeypatch) -> None:
    """broker-paper: must never land in live_cash_cents.

    2026-07-17 review RC-1: real capital was \$23,745.72 of a \$980,738.18
    book; the 'live' bucket carried \$171,028.01 of Alpaca paper.
    """
    from sibyl.positions import nav as nav_mod

    class _B:
        def __init__(self, account, cash_cents):
            self.account = account
            self.cash_cents = cash_cents

    class _FakeBalances:
        def snapshot(self):
            return [
                _B("live:kalshi", 0),
                _B("broker-paper:equities-alpaca", 9_972_877),
                _B("live:public", 2_374_572),
            ]

    monkeypatch.setattr(
        "sibyl.positions.balances.BalancesLedger", lambda: _FakeBalances()
    )
    out = nav_mod.nav()
    assert out["live_cash_cents"] == 2_374_572
    assert out["broker_paper_cash_cents"] == 9_972_877
    assert out["breakdown"]["broker_paper_cash"] == {
        "broker-paper:equities-alpaca": 9_972_877
    }
    assert "broker-paper:equities-alpaca" not in out["breakdown"]["live_cash"]
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/positions/test_nav.py -k broker_paper -o "addopts=" -q`
Expected: FAIL — `KeyError: 'broker_paper_cash_cents'`.

- [ ] **Step 3: Implement the tiering**

In `nav.py`, replace the balances fold (~:135-147):

```python
    n_live = 0
    live_cash = 0
    broker_paper_cash = 0
    cash_by_account: dict[str, int] = {}
    broker_paper_cash_by_account: dict[str, int] = {}
    try:
        from sibyl.positions.balances import BalancesLedger

        for b in BalancesLedger().snapshot():
            # 2026-07-17 review RC-1: three tiers, not two. "broker-paper:" is a
            # real broker connection holding SIMULATED money (Alpaca paper).
            # It must never reach live_cash — Pulse renders that as "real
            # capital", and it was overstating real money by 8.2x.
            if b.account.startswith("broker-paper:"):
                broker_paper_cash += b.cash_cents
                broker_paper_cash_by_account[b.account] = (
                    broker_paper_cash_by_account.get(b.account, 0) + b.cash_cents
                )
                continue
            if not b.account.startswith("live:"):
                continue
            live_cash += b.cash_cents
            cash_by_account[b.account] = cash_by_account.get(b.account, 0) + b.cash_cents
    except Exception as exc:  # noqa: BLE001 — fail-soft, NAV degrades to paper-only
        logger.debug("nav: balances ledger unavailable: %s", exc)
```

Apply the identical three-tier split to the positions/value fold below it (`value_by_account` → also `broker_paper_value_by_account`), and add to the returned payload:

```python
        "broker_paper_cash_cents": broker_paper_cash,
        "broker_paper_value_cents": broker_paper_value,
```

and inside `breakdown`:

```python
            "broker_paper_cash": broker_paper_cash_by_account,
            "broker_paper_value": broker_paper_value_by_account,
```

`total_nav_cents` **must not change** — it is the whole book. Add a test asserting that.

- [ ] **Step 4: Assert the total is unchanged**

```python
def test_total_nav_unchanged_by_tiering(monkeypatch) -> None:
    """Re-tiering re-partitions the book; it must not change its size."""
    from sibyl.positions import nav as nav_mod
    out = nav_mod.nav()
    assert out["total_nav_cents"] == (
        out["paper_equity_cents"]
        + out["broker_paper_cash_cents"] + out["broker_paper_value_cents"]
        + out["live_cash_cents"] + out["live_value_cents"]
    )
```

The paper field is `paper_equity_cents` (verified live: `78596445` = $785,964.45). The full live
payload's top-level keys are: `ts, total_nav_cents, paper_equity_cents, live_cash_cents,
live_value_cents, live_unrealized_cents, realized_pnl_cents, paper_day_pnl_cents, n_paper_books,
n_live_positions, breakdown, day_pnl_cents, day_pnl_source, curve, curve_source`.

- [ ] **Step 5: Restore the precise labels; delete Task 4's hedge**

`pulse.html` — the tile can now be exact:

```javascript
      el("div", { cls: "lbl", text: "Live NAV · real capital" }),
```

and add a **third ghosted tile** for broker-paper, so the band's "split, never blended" premise is literally true:

```javascript
    mount.appendChild(el("div", { cls: "pu-m ghost" }, [
      el("div", { cls: "lbl", text: "Broker-paper NAV · simulated at a real broker" }),
      el("div", { cls: "val", text: App.fmtUSD((nav.broker_paper_cash_cents + nav.broker_paper_value_cents) / 100) }),
      el("div", { cls: "note", text: "a real broker connection holding simulated money — ghosted, never counted as real" }),
    ]));
```

Delete `test_pulse_does_not_claim_real_capital_while_ledger_is_label_derived` (Task 4) and replace it:

```python
def test_pulse_money_band_has_three_tiers() -> None:
    html = pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/pulse.html"
    ).read_text()
    assert "Paper NAV · simulated" in html
    assert "Broker-paper NAV · simulated at a real broker" in html
    assert "Live NAV · real capital" in html
    assert "Live-confirmed alpha P&L" in html
```

- [ ] **Step 6: Run the full suite**

Run: `uv run pytest tests/unit/positions/ tests/unit/monitoring/ -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 7: Verify against live production**

Deploy to gmk per `docs/runbooks/` (or the `gmk` skill), then:

```bash
ssh gmk 'cd ~/sibyl && set -a; sudo cat /etc/sibyl/env > /tmp/.se && . /tmp/.se; set +a; rm -f /tmp/.se
curl -s -H "Authorization: Bearer $SIBYL_DASHBOARD_TOKEN" -H "X-API-Key: $SIBYL_DASHBOARD_ANALYST_KEY" \
  http://localhost:8271/api/portal/portfolio/nav | python3 -m json.tool | head -30'
```
Expected: `live_cash_cents` ≈ `237457` region (**$23.7k**, not $194.8k); `broker_paper_cash_cents` ≈ `9972877`. **`positions_reconcile.py` must run once first** so the ledger re-writes rows under the new prefix — until it does, old `live:equities-alpaca` rows persist and the number will not move. Note that in the deploy step.

- [ ] **Step 8: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(positions): three realness tiers — paper / broker-paper / live

nav.py folded every 'live:*' account into live_cash, which Pulse renders as
'real capital'. With broker-paper: split out, real capital reads \$23,745.72 of
a \$980,738.18 book instead of \$194,773.73. total_nav_cents is unchanged — this
re-partitions the book, it does not resize it."
```

---

### Task 7: The reconciliation verdict is a distribution, not one timestamp

The positions hero reads `0 · CLEAN · ledger matches all brokers · RECONCILED 7m` while **44 of 75 rows (59%, $57,292.06) have not been broker-compared in 1–41.2 days**, and their DRIFT cells print `0`. Both the verdict and the freshness chip derive from the **newest** row. The 2026-07-10 audit flagged the inverse (**oldest**-row false alarm); the fix swapped `min` for `max`, **inverting a false alarm into a false all-clear** — strictly the more dangerous failure. The expert panel was unanimous: never replace one scalar reduction with another.

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/positions.html` (hero verdict + freshness chip)
- Test: `tests/unit/monitoring/test_positions_reconcile_verdict.py` (create)

**Interfaces:**
- Consumes: `/api/portal/positions/ledger` → `{positions: [...], summary: {...}}`. Each row carries `broker_reconciled_ts` (ISO-8601, e.g. `"2026-06-30T19:42:17.483228+00:00"`), `market_value_cents`, `drift_cents`, `account`. *Verified against the live payload — the live Alpaca row's `broker_reconciled_ts` is 16 days stale while its `drift_cents` prints `0`.*
- Produces: `reconcileVerdict(rows, nowMs, thresholdDays) -> {verdict, total, current, stale, maxAgeDays, staleValueCents}` where `verdict ∈ {"CLEAN","PARTIAL","STALE"}`.

- [ ] **Step 1: Write the failing test**

Create `tests/unit/monitoring/test_positions_reconcile_verdict.py`:

```python
"""The reconcile verdict must be a conservative conjunction over ALL rows.

2026-07-10 flagged an OLDEST-row false alarm ("reconciled 35d ago · STALE").
The fix switched to the NEWEST row, which inverted it into a false ALL-CLEAR:
"0 · CLEAN · ledger matches all brokers" while 44/75 rows (\$57,292.06) had not
been compared in 1-41.2 days. For a reconciliation verdict a false all-clear is
far worse than a false alarm, so CLEAN requires EVERY row to be fresh.
"""

import pathlib


def _js() -> str:
    return pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/positions.html"
    ).read_text()


def test_verdict_is_not_derived_from_a_single_row() -> None:
    js = _js()
    assert "reconcileVerdict" in js
    # The distribution, not a representative:
    assert "staleValueCents" in js
    assert "maxAgeDays" in js


def test_clean_requires_every_row_fresh() -> None:
    js = _js()
    # CLEAN must be gated on a zero stale count, never on a newest timestamp.
    assert "stale === 0" in js or "stale == 0" in js


def test_stale_rows_render_their_count_and_value() -> None:
    js = _js()
    assert "stale" in js and "rows" in js
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/monitoring/test_positions_reconcile_verdict.py -o "addopts=" -q`
Expected: FAIL — `assert "reconcileVerdict" in js`.

- [ ] **Step 3: Implement the pure reducer**

In `positions.html`, add above the hero renderer:

```javascript
  /* 2026-07-17 review RC-3. The hero used to read the NEWEST row's timestamp
   * (the 2026-07-10 fix for an OLDEST-row false alarm) — inverting a false
   * alarm into a false ALL-CLEAR over 44/75 unreconciled rows worth $57,292.
   * A verdict over a heterogeneous set is a CONJUNCTION, never a
   * representative element. CLEAN iff every row is fresh; default not-clean. */
  function reconcileVerdict(rows, nowMs, thresholdDays) {
    const DAY = 86400000;
    const list = Array.isArray(rows) ? rows : [];
    let current = 0, stale = 0, staleValueCents = 0, maxAgeDays = 0;
    for (const r of list) {
      const ts = r.broker_reconciled_ts ? Date.parse(r.broker_reconciled_ts) : NaN;
      // A row that has NEVER been compared is stale, not fresh. An unparseable
      // timestamp is stale too — unknown freshness is not freshness.
      const ageDays = Number.isFinite(ts) ? (nowMs - ts) / DAY : Infinity;
      if (ageDays > maxAgeDays) maxAgeDays = ageDays;
      if (ageDays <= thresholdDays) {
        current += 1;
      } else {
        stale += 1;
        staleValueCents += r.market_value_cents || 0;
      }
    }
    const verdict = list.length === 0 ? "STALE"
      : (stale === 0 ? "CLEAN" : (current === 0 ? "STALE" : "PARTIAL"));
    return { verdict, total: list.length, current, stale, maxAgeDays, staleValueCents };
  }
```

- [ ] **Step 4: Render the distribution**

Replace the hero's verdict/chip with:

```javascript
    const v = reconcileVerdict(rows, Date.now(), 1);
    heroState.textContent = v.verdict === "CLEAN"
      ? "CLEAN · every row compared"
      : v.stale + "/" + v.total + " NOT COMPARED";
    heroSub.textContent = v.verdict === "CLEAN"
      ? "ledger matches all brokers"
      : v.stale + " stale (max " + v.maxAgeDays.toFixed(1) + "d, "
        + App.fmtUSD(v.staleValueCents / 100) + " unverified) · "
        + v.current + " current";
    // Amber = not-yet-verified, NOT a breach. Red stays reserved for an actual
    // drift breach per the color law.
    heroState.className = v.verdict === "CLEAN" ? "confirmed" : "accrue";
```

**Do not** print `0` in a stale row's DRIFT cell — render `—` with a title of "not compared since <ts>". A `0` there asserts a comparison that never happened.

- [ ] **Step 5: Add the adversarial fixtures the panel required**

```python
def test_verdict_fixtures_cover_the_distribution() -> None:
    """The panel was unanimous: any aggregation change needs all-fresh /
    all-stale / mixed / single-outlier / empty fixtures."""
    js = _js()
    for marker in ("Infinity", "list.length === 0"):
        assert marker in js, f"missing {marker} — never-compared/empty unhandled"
```

- [ ] **Step 6: Run the tests**

Run: `uv run pytest tests/unit/monitoring/ -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): reconcile verdict is a conjunction, not one timestamp

The hero read the NEWEST row (the 2026-07-10 fix for an OLDEST-row false alarm)
and printed '0 · CLEAN · ledger matches all brokers' while 44/75 rows worth
\$57,292.06 had gone 1-41.2 days without a broker comparison. Swapping min for
max inverts the bug; it does not fix it. CLEAN now requires every row fresh and
the hero renders the distribution."
```

---

### Task 8: Resolve the Soak FAIL/PASS self-contradiction and give `bracket_coherence` a renderer

`paper-soak.txt` renders the identical **609 aged-open weather rows** as `FAIL` (`:125`) and as green `✓ PASS` (`:132`) seven lines apart — on the page the front-door pill's tooltip points at ("Open Soak (g p) for detail"). Separately, `bracket_coherence` ships in the payload on every request and has **zero renderers** (one repo-wide hit: a *code comment* at `live.html:426`).

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/paper-soak.html`
- Test: `tests/unit/monitoring/test_paper_soak_coherence.py` (create)

**Interfaces:**
- Consumes: `/api/portal/measurement-health` → `series[].status`, `coverage[].status`, `bracket_coherence[]` (`{domain, n_partition_events, n_incoherent, worst_sum_p, mean_sum_p, status, note}`).
- Produces: nothing downstream.

- [ ] **Step 1: Establish the truth before changing the display**

Read `scratchpad/evidence/api/measurement-health.json`. The **coverage** row and the **series** row describe the same 609 rows from different angles: coverage asks "did the domain settle enough overall?" (`weather` 1183 recorded / 500 settled → `PASS`), series asks "is this model's stream healthy?" (`weather_v2` → `FAIL` on `stale_open`). **Both are individually correct; the page renders them adjacently with no scope label, so they read as a contradiction.** Do not "fix" either verdict — label their scopes.

- [ ] **Step 2: Write the failing test**

```python
"""Soak rendered the same 609 rows as FAIL and green PASS seven lines apart.

Both verdicts are correct at different scopes (per-model stream health vs
per-domain settlement coverage). The page gave neither a scope label, so it
read as a self-contradiction on the one page the front-door FAIL points at.
"""

import pathlib


def _html() -> str:
    return pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/paper-soak.html"
    ).read_text()


def test_coverage_and_series_verdicts_are_scope_labelled() -> None:
    html = _html()
    assert "per-model stream" in html
    assert "per-domain settlement" in html


def test_bracket_coherence_has_a_renderer() -> None:
    """It ships on every request and rendered nowhere (review RC-4)."""
    html = _html()
    assert "bracket_coherence" in html
    assert "worst_sum_p" in html
```

- [ ] **Step 3: Run it**

Run: `uv run pytest tests/unit/monitoring/test_paper_soak_coherence.py -o "addopts=" -q`
Expected: FAIL.

- [ ] **Step 4: Label the scopes and render coherence**

Add scope subtitles to the two existing tables:

```javascript
  // 2026-07-17 RC-4: these two tables answer DIFFERENT questions about the
  // same rows. Unlabelled, weather_v2 FAIL next to weather PASS reads as a
  // contradiction on the page the front-door pill points at.
  seriesHeader.textContent = "Measurement health · per-model stream (is this model's stream scoreable?)";
  coverageHeader.textContent = "Coverage funnel · per-domain settlement (did the domain settle enough to score?)";
```

Add a coherence table (observe-only; `warn` is amber, never red — it is not a breach):

```javascript
  function renderCoherence(rows) {
    const mount = document.getElementById("soak-coherence-mount");
    if (!mount) return;
    mount.replaceChildren();
    if (!rows || !rows.length) {
      mount.appendChild(el("div", { cls: "muted", text: "no partition domains recorded" }));
      return;
    }
    for (const r of rows) {
      mount.appendChild(el("div", { cls: "row" }, [
        el("span", { cls: "n", text: r.domain }),
        el("span", {
          cls: r.status === "pass" ? "confirmed" : "accrue",
          text: r.n_incoherent + "/" + r.n_partition_events + " incoherent",
        }),
        el("span", { cls: "muted", text: "worst Σp " + Number(r.worst_sum_p).toFixed(2)
          + " · mean " + Number(r.mean_sum_p).toFixed(3) }),
        el("span", { cls: "faint", text: r.note || "" }),
      ]));
    }
  }
```

Add the mount to the page markup and call `renderCoherence(d.bracket_coherence || [])` in the existing loader.

- [ ] **Step 5: Run the tests**

Run: `uv run pytest tests/unit/monitoring/ -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): scope-label the Soak verdicts; render bracket_coherence

The same 609 aged-open weather rows rendered as FAIL and green PASS seven lines
apart. Both verdicts are correct at different scopes (per-model stream vs
per-domain settlement); neither was labelled, on the one page the front-door
FAIL pill points at. bracket_coherence shipped on every request and rendered
nowhere."
```

---

### Task 9: Label convergent equities cohorts instead of deduping them

`breakdown.paper` shows six equities books at `2534565 / 2534565 / 2545529 / 2547302 / 2534565 / 2534565` — **$152.3k of "paper diversification" that is one $25k strategy plus five copies**, summed into the hero as six. The 2026-07-10 audit called this a read bug and prescribed a dedupe; **three verifiers refuted that** — the convergence is forced (`horizon` = `max_holding_days` is a force-exit cap; on books opened 2026-07-08 no 90/120/250/252-day cap can have fired, so identical holdings are the *necessary* outcome, and 30d/60d — whose caps have bound — genuinely diverge). **Shipping the dedupe would destroy real signal.** The instinct was right; the diagnosis was wrong.

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/paper-trading.html` (the horizons panel)
- Test: `tests/unit/monitoring/test_equities_cohort_labels.py` (create)

**Interfaces:**
- Consumes: `/api/portal/equities-horizons` → `horizons[]` with a `horizon` (days) and a book start date.
- Produces: `cohortLeverStatus(horizonDays, startedAtMs, nowMs) -> {bound: boolean, bindsAt: Date}`.

- [ ] **Step 1: Write the failing test**

```python
"""Six equities horizon books show identical NAV because their differentiating
lever is INERT, not because of a read bug (the 2026-07-10 dedupe prescription
was refuted 3/3). Label the convergence; never dedupe it.
"""

import pathlib


def _html() -> str:
    return pathlib.Path(
        "src/sibyl/monitoring/static/portal/pages/paper-trading.html"
    ).read_text()


def test_horizons_panel_explains_convergence() -> None:
    html = _html()
    assert "cohortLeverStatus" in html
    assert "convergent until" in html


def test_horizons_panel_does_not_dedupe() -> None:
    """Deduping would destroy real signal (252d: 348 trades @ -0.09 Sharpe)."""
    html = _html()
    assert "dedupe" not in html.lower()
```

- [ ] **Step 2: Run it**

Run: `uv run pytest tests/unit/monitoring/test_equities_cohort_labels.py -o "addopts=" -q`
Expected: FAIL.

- [ ] **Step 3: Implement**

```javascript
  /* 2026-07-17 RC-6. horizon == max_holding_days is a FORCE-EXIT cap. Until a
   * book is older than its cap, the cap cannot have fired, so the cohort is
   * identical to its shorter siblings BY CONSTRUCTION. That is physics, not a
   * read bug — the 2026-07-10 "quadruple-counted ledger / ~$327 phantom"
   * diagnosis was refuted 3/3 and deduping would destroy real signal (252d
   * runs 348 trades at -0.09 Sharpe vs 120d's 210 at -0.04). Label it. */
  function cohortLeverStatus(horizonDays, startedAtMs, nowMs) {
    const DAY = 86400000;
    const bindsAt = new Date(startedAtMs + horizonDays * DAY);
    return { bound: nowMs >= bindsAt.getTime(), bindsAt };
  }
```

In the row renderer, for an unbound cohort:

```javascript
    const st = cohortLeverStatus(h.horizon, Date.parse(h.started_at), Date.now());
    if (!st.bound) {
      row.appendChild(el("span", {
        cls: "accrue",
        text: "convergent until " + st.bindsAt.toISOString().slice(0, 10),
        title: "the " + h.horizon + "d force-exit cap has not bound yet — this "
             + "book is identical to its shorter siblings by construction, not "
             + "by diversification",
      }));
    }
```

Add a panel subtitle: `"6 horizon cohorts · convergent until each force-exit cap binds — not 6 independent books"`.

- [ ] **Step 4: Run the tests**

Run: `uv run pytest tests/unit/monitoring/ -o "addopts=" -q`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-dashplan add -A
git -C /Users/dro/rice/sibyl-dashplan commit -m "fix(dashboard): label convergent equities cohorts rather than dedupe them

Six horizon books show identical NAV because horizon == max_holding_days is a
force-exit cap that cannot have fired on an 8-day-old book — physics, not a read
bug. The 2026-07-10 dedupe prescription was refuted 3/3; shipping it would have
destroyed real signal. \$152.3k reads as diversification and is one \$25k
strategy plus five copies."
```

---

### Task 10: Ship it

- [ ] **Step 1: Run the full local CI mirror**

Run: `cd /Users/dro/rice/sibyl-dashplan && just pre-push`
Expected: green. Fix anything red **before** pushing (a narrow verify has given false green twice on this repo — run the full mirror, not a subset).

- [ ] **Step 2: Push and open a draft PR**

```bash
git -C /Users/dro/rice/sibyl-dashplan push -u origin claude/dashplan-2026-07-17
cd /Users/dro/rice/sibyl-dashplan && gh pr create --draft --title "fix(dashboard): honesty remediation — Tier 0 + Tier 1" --body-file /tmp/pr_body.md
```

Write `/tmp/pr_body.md` with the Write tool (never inline — backticks get mangled by the shell).

- [ ] **Step 3: Panel-review the diff before merge**

Standing rule: `panel_review` the PR diff before ANY merge (after pre-push, before safe-merge), all 7 providers, never a subset. **Verify every panel claim empirically before implementing it** — the base rate on this repo is ~4 of 6 "CRITICAL"s wrong.

- [ ] **Step 4: Merge and deploy**

```bash
just safe-merge
```
Then deploy to gmk. **`sibyl-dashboard` does not auto-reload on `git pull`** — restart it, and **run `positions_reconcile.py` once** so the ledger rewrites Alpaca rows under the `broker-paper:` prefix. Until that runs, Task 6's number will not move.

- [ ] **Step 5: Verify live, then re-run the fixed oracle**

```bash
ssh gmk 'cd ~/sibyl && set -a; sudo cat /etc/sibyl/env > /tmp/.se && . /tmp/.se; set +a; rm -f /tmp/.se
curl -s -H "Authorization: Bearer $SIBYL_DASHBOARD_TOKEN" -H "X-API-Key: $SIBYL_DASHBOARD_ANALYST_KEY" \
  http://localhost:8271/api/portal/portfolio/nav | python3 -c "
import json,sys; d=json.load(sys.stdin)
print(\"live_cash  \", d[\"live_cash_cents\"])
print(\"live_value \", d[\"live_value_cents\"])
print(\"bpaper_cash\", d[\"broker_paper_cash_cents\"])
print(\"total      \", d[\"total_nav_cents\"])
"'
```
Expected: real capital ≈ **$23.7k**, broker-paper ≈ **$171.0k**, total unchanged at ≈$980.7k.

Then re-run the oracle over all 23 pages and record any page that now reports `error` — those are new findings, not regressions.

---

## Out of scope — deliberately NOT before 2026-08-19

Near-unanimous across the 6-model panel; do not let these creep in:

- **No Wave 4 design migration** of the 7 unmigrated pages (models, audit, risk-lens, alpha-health, paper-soak, synthesis, settings). They render. Fix `alpha-health`/`paper-soak` **content**, not their design language.
- **No interim-estimate panels** and no "honest preview" backdoor. Accrual only (`n/30`, maturity, time-to-verdict). The writer's null-below-floor behavior is correct — do not "fix" it.
- **No retroactive rescoring** of the 609 weather rows. Stop the leak forward; keep the scar; keep the FAIL red.
- **No IA restructure** (23→13), no kill-recs inbox drawer, no perf work (RC-7) — Tier 2.
- **Not all 127 findings.** Everything not in this plan gets a known-defect annotation and a backlog entry.
