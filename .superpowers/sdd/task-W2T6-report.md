# W2-T6 Chart Additions — Implementation Report

## Overview

Four inline charts wired to existing data endpoints, plus a new conviction
histogram for the Festina page. All changes are display-only and fail-soft.

---

## Chart 1: Underwater Area Chart (risk.html · `bootDrawdownTable`)

**Endpoint:** `/api/portal/risk/series?days=30`

**Implementation:**
- The risk series payload already ships `{ts, equity_cents}` per strategy.
- `bootDrawdownTable` now aggregates equity across ALL strategies into a `tsMap`
  keyed by millisecond timestamp before rendering the existing bar table.
- Runs a single-pass running-peak scan to compute `(eq − peak) / peak` per
  timestamp (strictly ≤ 0).
- Renders via `SibylWidgets.LineChart` with `area: true`, `color: "#ff3d71"`,
  `yMax: 0`, `height: 120`, and a `threshold` at 0 so the zero line is visible.
- Falls back gracefully when `tsSorted.length < 2` — just skips the chart div
  and renders the existing bar table directly.
- Chart lives in a new `<div id="risk-dd-chart-mount">` prepended to
  `#risk-dd-mount` via `mount.replaceChildren(chartDiv)` before bar table is
  appended.

---

## Chart 2: Composite IC Line Chart (festina.html · `bootTrend`)

**Endpoint:** `/api/portal/festina/details` → `composite_trend`

**Implementation:**
- `bootTrend` now renders a `LineChart` ABOVE the existing DenseTable.
- Trend array is already `.slice().reverse()` (oldest → newest) before use.
- `icPoints` filters out any NaN rank_ic values before passing to the chart.
- ADR-002 kill-trigger threshold at 0.08 rendered as a red dashed line with
  label `"ADR-002 trigger 0.08"`.
- DenseTable is now rendered into a separate `tableDiv` appended after the chart
  div — no data removed, just chart added above.
- Falls back to a muted "insufficient points" message when `icPoints.length < 2`.

---

## Chart 3: Conviction Distribution Histogram (festina.html · `bootConvictionDist`)

**Endpoint:** `/api/portal/festina/details` → `conviction_distribution` + `min_conviction`

**Server side (`portal_routes.py`):**
1. Two new keys added to the `result` dict initializer: `"conviction_distribution": []`
   and `"min_conviction": None`.
2. Inside the PG block, after the composite_trend query, a new query fetches ALL
   composites for the latest run from `festina_shadow_positions`.
3. Python-side bucketing into 20 equal-width bins from −1.0 to +1.0 (avoids
   SQL `width_bucket` dialect differences). Each bin: `{lo, hi, count}`.
4. `min_conviction` is read from `AllocatorConfig().min_conviction` (a frozen
   dataclass default = 0.3) via a local import after the PG block. Falls back
   to the hardcoded default 0.3 on any import error.

**Client side:**
- New `bootConvictionDist(data)` function renders a hand-rolled SVG bar chart.
- Bars colored by whether `b.lo >= min_conviction` (green = above gate, blue =
  below gate).
- Gate marker: vertical yellow dashed line at the gate x-position with label.
- X-axis labels at −1.0, 0.0, +1.0.
- Legend below the chart.
- Summary element (`#festina-conviction-summary`) shows total names + count
  above gate.

**HTML widget** inserted between Row 2 (verdicts/trend) and Row 3 (HOLDs/EXITs)
as `data-widget-id="festina-conviction-dist"`.

Call added to `App.pages.festina` between `bootTrend(data)` and `bootHolds(data)`.

---

## Chart 4: NAV Sparkline (portal.js + index.html)

**Endpoint:** `/api/portal/portfolio/nav?curve=true&window_h=168`

**Wire-cost mitigation:**
The topbar polls the scalar NAV every 5s (`refreshTopbar`). Adding the full
7-day curve to that poll would hit the server 12× more often than needed.
Solution: separate `startNavSparkPoll()` that fires at 60s intervals — the
curve endpoint is called once per minute, not 12× per minute.

**Implementation:**
- `index.html`: Added `<svg id="topbar-nav-spark" style="vertical-align:middle;
  margin-left:6px" width="70" height="18">` inline in the NAV stat span.
- `portal.js`:
  - `_navSparkTimer: null` property added to App.
  - `_refreshNavSpark()` async method: visibility-gated, finds the SVG element,
    fetches the curve, maps `data.curve[].nav_cents` to a number array, and
    calls `SibylWidgets.Spark.render(svgEl, {...})`. All errors caught silently
    (sparkline is decorative).
  - `startNavSparkPoll()`: idempotent (guards on `_navSparkTimer`), fires an
    immediate one-shot then starts the 60s interval.
  - Wired in `init()` after `startCiHealthPoll()`.
  - `visibilitychange` handler added in `init()`: on tab-return calls
    `refreshTopbar()`, `_refreshCiHealth()`, `_refreshNavSpark()`.

---

## Tests

**File:** `tests/unit/monitoring/test_w2t6_charts.py`

4 tests, all passing:
1. `test_conviction_distribution_key_present` — key exists, is a list.
2. `test_min_conviction_key_present` — key exists, value ≈ 0.3 (AllocatorConfig default).
3. `test_pg_failure_conviction_dist_degrades_gracefully` — PG boom → `[]` + 0.3.
4. `test_conviction_distribution_empty_when_no_run` — no festina_meta → `[]`.

Fixture pattern mirrors `test_portal_audit_2026-05-02.py` exactly.

---

## Manual Verification Steps

1. Navigate to `#risk` → drawdown widget should show an underwater area chart
   (red fill, clipped at 0) ABOVE the per-strategy drawdown bars.
2. Navigate to `#festina` → composite IC trend widget should show a line chart
   with a red threshold line at 0.08 above the existing DenseTable.
3. On `#festina`, a new "Conviction distribution · gate line" widget should appear
   between the verdict/trend row and the top-HOLDs/EXITs row. With live data
   it shows bars colored green (above gate) vs blue (below gate).
4. The topbar NAV label should show a small blue sparkline to the right of the
   dollar value. It populates within ~1s of page load and refreshes every 60s.

---

## Files Changed

- `src/sibyl/monitoring/portal_routes.py` — `conviction_distribution` + `min_conviction` in `/api/portal/festina/details`
- `src/sibyl/monitoring/static/portal/pages/risk.html` — underwater area chart in `bootDrawdownTable`
- `src/sibyl/monitoring/static/portal/pages/festina.html` — IC chart in `bootTrend`, `bootConvictionDist` function, conviction widget HTML, `bootConvictionDist` call
- `src/sibyl/monitoring/static/portal/js/portal.js` — `_navSparkTimer`, `_refreshNavSpark`, `startNavSparkPoll`, `visibilitychange` handler, `startNavSparkPoll()` call in `init()`
- `src/sibyl/monitoring/static/portal/index.html` — `<svg id="topbar-nav-spark">` in NAV stat
- `tests/unit/monitoring/test_w2t6_charts.py` — NEW: 4 tests for conviction_distribution + min_conviction
