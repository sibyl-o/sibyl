# Pulse Wave 0 — Design System Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land the Pulse design system — semantic color tokens, shared DOM/sparkline builders, widget + shell skin, pulse.html dogfood — as one PR that every Wave 1–4 page migration builds on.

**Architecture:** Additive-first CSS in `portal.css` (new `--live/--warn/--accrue/--breach/--confirmed/--pnl-*` tokens + shared `.pu-*` component classes; legacy token *names* kept, values re-pointed to the Pulse palette so the whole portal shifts hue consistently with **zero geometry changes**). Pulse's page-local `el()/svgEl()/sparkline()/rail()` helpers extract to `js/widgets/dom.js` + `js/widgets/spark.js` under the existing `window.SibylWidgets` namespace. `pulse.html` then consumes the shared system (dogfood). A `pre-pulse` chip in `portal.js navigate()` marks unmigrated pages.

**Tech Stack:** Vanilla JS (no build step; IIFE modules on `window.SibylWidgets`), plain CSS custom properties, pytest content-contract tests (the repo has no JS test runner; `node --check` validates syntax).

**Spec:** `docs/superpowers/specs/2026-07-10-portal-pulse-redesign-design.md` (§2 language, §4 Wave 0 table + blast-radius rules).

## Global Constraints

- **Presentation-only**: zero endpoint, route, or data-semantics changes.
- **Zero geometry changes to legacy shared classes** (`.widget`, `.badge`, `table.dense`, `.grid`): color and typography only — padding/row-height/margins/border-widths byte-identical.
- Color law (spec §2.1): `--live #3DD9C6` · `--accrue #E8A33D` · `--warn #E8713D` · `--breach #E5534B` · `--confirmed #2BD97C` (reserved) · `--pnl-up #2BD97C` / `--pnl-down #E5534B` digits-only.
- Status pills always carry a text label (color never sole signal).
- Focus ring: `2px solid var(--live)` outline, `2px` offset (spec §2.5).
- Motion tokens: `--t-fast: 120ms`, `--t-data: 250ms`; no entrance animations; all motion suppressed under `prefers-reduced-motion` (spec §2.6).
- Z-index ladder: `--z-base 0 · --z-sticky 100 · --z-dropdown 200 · --z-overlay 300 · --z-modal 400 · --z-toast 500` (spec §2.8).
- Widget namespace is `window.SibylWidgets` (NOT `W` — pages alias it locally). `SibylWidgets.Spark` is TAKEN by `line-chart.js`; the new sparkline module registers as `SibylWidgets.Sparkline`.
- Script order in `index.html`: `dom.js` before `spark.js` before the existing widget block (spark.js uses dom.js's `el`).
- Every commit from the worktree: `git -C /Users/dro/rice/sibyl-redesign …` (literal path — `cd &&` compounds trip the session guard).
- Lint gates that must stay green: `uv run python scripts/check_innerhtml_escapes.py` (18-entry baseline, never grows), `uv run python scripts/check_portal_pages_drift.py`.

## File Map

| File | Action | Responsibility |
|---|---|---|
| `src/sibyl/monitoring/static/portal/css/portal.css` | Modify (append + token edits) | tokens, shared `.pu-*` classes, legacy hue re-point, focus/motion/z ladder |
| `src/sibyl/monitoring/static/portal/js/widgets/dom.js` | Create | `SibylWidgets.dom = { el, svgEl, freshChip }` |
| `src/sibyl/monitoring/static/portal/js/widgets/spark.js` | Create | `SibylWidgets.Sparkline = { sparkline, rail }` |
| `src/sibyl/monitoring/static/portal/index.html` | Modify | script tags for dom.js/spark.js; sidebar group-label eyebrow classes |
| `src/sibyl/monitoring/static/portal/js/portal.js` | Modify | `PULSE_MIGRATED` set + `pre-pulse` chip in `navigate()` |
| `src/sibyl/monitoring/static/portal/pages/pulse.html` | Modify | consume shared dom/spark; delete local copies; drop duplicated scoped CSS |
| `tests/unit/monitoring/test_portal_pulse_system.py` | Create | content-contract tests for all of the above |

---

### Task 1: Design tokens + shared component CSS (portal.css)

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/css/portal.css` (`:root` block at lines 17–52; append new sections at end of file, currently 896 lines)
- Test: `tests/unit/monitoring/test_portal_pulse_system.py`

**Interfaces:**
- Produces: CSS custom properties `--live, --accrue, --warn, --breach, --confirmed, --pnl-up, --pnl-down, --surf, --surf2, --hair, --fs-big, --fs-verdict, --fs-section, --t-fast, --t-data, --z-base…--z-toast, --focus-ring`; shared classes `.pu-hero, .pu-eyebrow, .pu-tile, .pu-pill(.ok/.warn/.fail/.mute/.accruing), .pu-rail/.pu-track, .pu-big, .pu-card, .pu-money/.pu-m(.ghost/.anchor), .pu-funnel, .pu-caveat, .pu-sub, .pu-empty, .pnl-up, .pnl-down`. Tasks 3/5 and every wave page consume these.

- [ ] **Step 1: Write the failing content-contract test**

Create `tests/unit/monitoring/test_portal_pulse_system.py`:

```python
"""Content contracts for the Pulse Wave-0 design system (spec 2026-07-10).

These are static-file contracts, not behavior tests — the portal has no JS
test runner, so we pin the load-bearing facts: tokens exist, legacy geometry
is untouched, shared modules register the right names, and pulse.html no
longer carries private copies of the shared helpers.
"""

from pathlib import Path

PORTAL = Path("src/sibyl/monitoring/static/portal")


def _read(rel: str) -> str:
    return (PORTAL / rel).read_text(encoding="utf-8")


class TestTokens:
    def test_semantic_tokens_defined(self):
        css = _read("css/portal.css")
        for token in (
            "--live: #3DD9C6", "--accrue: #E8A33D", "--warn-c: #E8713D",
            "--breach: #E5534B", "--confirmed: #2BD97C",
            "--pnl-up: #2BD97C", "--pnl-down: #E5534B",
            "--surf: #161b22", "--hair: #242b34",
            "--fs-big:", "--fs-verdict:", "--fs-section:",
            "--t-fast: 120ms", "--t-data: 250ms",
            "--z-sticky: 100", "--z-modal: 400", "--z-toast: 500",
        ):
            assert token in css, f"missing token {token!r}"

    def test_legacy_token_names_survive(self):
        """Unmigrated pages reference --green/--red/--amber/--blue by name;
        the names must keep resolving (values re-pointed to Pulse hues)."""
        css = _read("css/portal.css")
        for name in ("--green:", "--red:", "--amber:", "--blue:"):
            assert name in css, f"legacy token {name!r} removed too early"

    def test_legacy_geometry_frozen(self):
        """Wave-0 blast-radius rule: color/type only on legacy shared
        classes — the geometry lines must stay byte-identical."""
        css = _read("css/portal.css")
        assert "padding: 1px 6px;" in css          # .badge
        assert "grid-template-rows: 32px 1fr;" in css  # .app-shell

    def test_pulse_component_classes_shared(self):
        css = _read("css/portal.css")
        for cls in (".pu-hero", ".pu-eyebrow", ".pu-tile", ".pu-pill",
                    ".pu-track", ".pu-big", ".pu-card", ".pu-money",
                    ".pu-empty", ".pnl-up", ".pnl-down", ".pu-focusable"):
            assert cls in css, f"missing shared class {cls}"

    def test_status_pill_states(self):
        css = _read("css/portal.css")
        for state in (".pu-pill.ok", ".pu-pill.warn", ".pu-pill.fail",
                      ".pu-pill.mute", ".pu-pill.accruing"):
            assert state in css, f"missing pill state {state}"

    def test_healthy_badge_is_cyan_not_green(self):
        """Color law: a status *pill* that says healthy renders cyan.
        .badge.good re-points to --live; green stays reserved."""
        css = _read("css/portal.css")
        good = css.split(".badge.good", 1)[1].split("}", 1)[0]
        assert "--live" in good, ".badge.good must use var(--live), not green"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: FAIL — `missing token '--live: #3DD9C6'` (and the class assertions).

- [ ] **Step 3: Edit the `:root` token block**

In `css/portal.css`, replace the color token lines inside `:root` (keep everything else in the block):

```css
  /* ── Pulse semantic tokens (Wave 0, spec §2.1) ─────────────────────
   * cyan = healthy/live · amber = accruing (expected immaturity, form-
   * paired with a rail) · orange = warn (needs eyes this shift, labeled
   * pill) · red = BREACH ONLY · green = RESERVED (live-confirmed money /
   * passed gates) · --pnl-* = signed DIGITS only, never pills/fills. */
  --live: #3DD9C6;
  --accrue: #E8A33D;
  --warn-c: #E8713D;      /* -c suffix: .warn class name already taken */
  --breach: #E5534B;
  --confirmed: #2BD97C;
  --pnl-up: #2BD97C;
  --pnl-down: #E5534B;
  --surf: #161b22;        /* Pulse card surface */
  --surf2: #1c232c;
  --hair: #242b34;        /* Pulse hairline */

  /* Legacy names re-pointed to Pulse hues (spec §2.1: names survive the
   * migration so unmigrated pages keep resolving; removed in the final
   * cleanup PR). --green now = the reserved/confirmed green.  */
  --green: #2BD97C;
  --red: #E5534B;
  --amber: #E8A33D;
  --blue: #3DD9C6;

  /* type scale jumps (spec §2.2) */
  --fs-big: 30px;
  --fs-verdict: 20px;
  --fs-section: 13px;

  /* motion (spec §2.6) + layering (spec §2.8) */
  --t-fast: 120ms;
  --t-data: 250ms;
  --z-base: 0;
  --z-sticky: 100;
  --z-dropdown: 200;
  --z-overlay: 300;
  --z-modal: 400;
  --z-toast: 500;
```

(The old `--green: #00d68f; --red: #ff3d71; --amber: #ffaa00; --blue: #3b82f6;` lines are replaced by the block above. Everything else in `:root` — `--bg`, `--panel`, fonts, pads, `--font-scale` ladder — stays untouched.)

- [ ] **Step 4: Re-point the status-pill classes (color-only edits)**

Still in `portal.css`, edit exactly these existing rules (lines ~408–438):

```css
.muted { color: var(--muted); }
.pos { color: var(--pnl-up); }
.neg { color: var(--pnl-down); }
.warn { color: var(--warn-c); }
.info { color: var(--live); }
```

```css
.badge.bad  { background: rgba(229, 83, 75, 0.15); color: var(--breach); }
.badge.good { background: rgba(61, 217, 198, 0.12); color: var(--live); }
.badge.warn { background: rgba(232, 113, 61, 0.14); color: var(--warn-c); }
.badge.pos  { background: rgba(43, 217, 124, 0.13); color: var(--pnl-up); }
.badge.neg  { background: rgba(229, 83, 75, 0.15); color: var(--pnl-down); }
/* Bare color-only helpers — no chip background */
.bad  { color: var(--pnl-down); }
.good { color: var(--pnl-up); }
```

Rationale: `.badge.good` is a *status pill* → cyan (law). `.pos/.neg/.good/.bad` decorate *digits* → directional tokens. No padding/radius/size touched.

- [ ] **Step 5: Append the shared Pulse component classes**

At end of `portal.css` append (this is the pulse.html scoped CSS, de-scoped from `#pulse-root` to shared classes, tokens substituted):

```css
/* ═════════ Pulse design system (Wave 0, spec §2) ═════════
 * Shared component vocabulary for redesigned pages. Additive — nothing
 * above this banner changed geometry. Pages opt in class-by-class. */

/* verdict hero */
.pu-hero { display: flex; align-items: baseline; gap: 16px; flex-wrap: wrap;
  background: linear-gradient(#12161d, #0f1319); border: 1px solid var(--hair);
  border-radius: 6px; padding: 18px 20px; }
.pu-state { font-family: var(--font-mono); font-size: 26px; font-weight: 640; letter-spacing: .02em; }
.pu-substate { font-family: var(--font-mono); font-size: 13px; color: var(--muted); margin-top: 3px; }
.pu-hero-right { margin-left: auto; display: flex; align-items: center; gap: 18px; }
.pu-cd { text-align: right; font-family: var(--font-mono); }
.pu-cd .big { font-size: 26px; font-weight: 640; color: var(--live); }
.pu-cd .lbl { font-size: 11px; color: #5a6472; letter-spacing: .04em; }
.pu-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--accrue); display: inline-block; }
@media (prefers-reduced-motion: no-preference) { .pu-dot.pulse { animation: pu-pulse 2.4s ease-out infinite; } }
@keyframes pu-pulse { 0% { box-shadow: 0 0 0 0 rgba(232,163,61,.5); } 70% { box-shadow: 0 0 0 7px rgba(232,163,61,0); } 100% { box-shadow: 0 0 0 0 rgba(232,163,61,0); } }

/* numbered eyebrow */
.pu-eyebrow { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: .16em;
  text-transform: uppercase; color: #5a6472; margin: 6px 0 10px; display: flex; align-items: center; gap: 10px; }
.pu-eyebrow::after { content: ""; flex: 1; height: 1px; background: var(--hair); }
.pu-eyebrow .note { letter-spacing: 0; text-transform: none; font-size: 11px; color: var(--muted); }

/* status pill — label always required (color never sole signal) */
.pu-pill { font-family: var(--font-mono); font-size: 11px; padding: 2px 8px; border-radius: 3px; white-space: nowrap; }
.pu-pill.ok { color: var(--live); background: rgba(61,217,198,.1); }
.pu-pill.warn { color: var(--warn-c); background: rgba(232,113,61,.13); }
.pu-pill.accruing { color: var(--accrue); background: rgba(232,163,61,.12); }
.pu-pill.fail { color: var(--breach); background: rgba(229,83,75,.12); }
.pu-pill.mute { color: var(--muted); background: rgba(139,147,163,.1); }
.pu-pill.confirmed { color: var(--confirmed); background: rgba(43,217,124,.1); }

/* tile + grids */
.pu-sm { display: grid; grid-template-columns: repeat(4, 1fr); gap: 10px; }
@media (max-width: 1000px) { .pu-sm { grid-template-columns: repeat(2, 1fr); } }
@media (max-width: 600px) { .pu-sm { grid-template-columns: 1fr; } }
.pu-tile { background: var(--surf); border: 1px solid var(--hair); border-radius: 5px; padding: 11px 12px; }
.pu-tile.alarm { border-left: 2px solid var(--breach); }
.pu-tile .th { display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; }
.pu-tile .nm { font-family: var(--font-mono); font-size: 12px; color: #E6EAF0; }
.pu-tile .nm small { color: #5a6472; }
.pu-tile svg { display: block; width: 100%; height: 44px; }
.pu-tile .cap { font-family: var(--font-mono); font-size: 10.5px; color: var(--muted); margin-top: 6px; display: flex; justify-content: space-between; gap: 6px; }

/* maturity rail */
.pu-rail { margin-top: 7px; }
.pu-track { height: 5px; border-radius: 3px; background: #0e1219; border: 1px solid var(--hair); overflow: hidden; }
.pu-track > i { display: block; height: 100%; background: linear-gradient(90deg, #8a6626, var(--accrue)); }
.pu-track.done > i { background: linear-gradient(90deg, #2a8e84, var(--live)); }

/* cards / strips */
.pu-strip { display: grid; grid-template-columns: repeat(3, 1fr); gap: 10px; margin-top: 12px; }
@media (max-width: 900px) { .pu-strip { grid-template-columns: 1fr; } }
.pu-card { background: var(--surf); border: 1px solid var(--hair); border-radius: 5px; padding: 13px 14px; }
.pu-card .ct { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: .1em; text-transform: uppercase;
  color: #5a6472; margin-bottom: 8px; display: flex; justify-content: space-between; align-items: center; }
.pu-funnel { display: flex; align-items: center; gap: 6px; font-family: var(--font-mono); }
.pu-funnel .stg { text-align: center; }
.pu-funnel .stg .v { font-size: 18px; font-weight: 640; color: var(--live); }
.pu-funnel .stg .k { font-size: 9.5px; color: #5a6472; text-transform: uppercase; letter-spacing: .06em; }
.pu-funnel .arr { color: #5a6472; font-size: 13px; }
.pu-caveat { font-size: 11px; color: var(--accrue); margin-top: 9px; line-height: 1.4; }
.pu-big { font-family: var(--font-mono); font-size: 24px; font-weight: 640; }
.pu-sub { font-size: 11.5px; color: var(--muted); margin-top: 4px; line-height: 1.4; }
.pu-empty { color: #5a6472; font-family: var(--font-mono); font-size: 11.5px; padding: 8px 2px; }

/* honest money */
.pu-money { display: grid; grid-template-columns: 1fr 1fr 1.3fr; gap: 10px; }
@media (max-width: 900px) { .pu-money { grid-template-columns: 1fr; } }
.pu-m { border: 1px solid var(--hair); border-radius: 5px; padding: 13px 14px; }
.pu-m.ghost { background: repeating-linear-gradient(45deg, #12151b, #12151b 6px, #10131a 6px, #10131a 12px);
  border-style: dashed; border-color: var(--hair); }
.pu-m.anchor { background: rgba(61,217,198,.05); border-color: #2a8e84; }
.pu-m .lbl { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: .06em; text-transform: uppercase; color: #5a6472; }
.pu-m .val { font-family: var(--font-mono); font-size: 22px; margin-top: 6px; }
.pu-m.ghost .val { color: var(--muted); }
.pu-m.anchor .val { color: var(--live); font-size: var(--fs-big); font-weight: 640; }
.pu-m .note { font-size: 11px; color: #5a6472; margin-top: 6px; line-height: 1.4; }

/* ops strip */
.pu-ops { display: flex; gap: 0; border: 1px solid var(--hair); border-radius: 5px; overflow: hidden;
  font-family: var(--font-mono); font-size: 12px; flex-wrap: wrap; }
.pu-ops > div { padding: 11px 15px; flex: 1; min-width: 150px; display: flex; align-items: center; gap: 8px;
  border-right: 1px solid var(--hair); }
.pu-ops > div:last-child { border-right: 0; }
.pu-ops .n { font-weight: 640; }

/* directional digits (spec §2.1: DIGITS ONLY, never a pill/fill) */
.pnl-up { color: var(--pnl-up); }
.pnl-down { color: var(--pnl-down); }

/* interaction states (spec §2.5) — opt-in via .pu-focusable */
.pu-focusable:focus-visible { outline: 2px solid var(--live); outline-offset: 2px; }
button:focus-visible, a:focus-visible, input:focus-visible, select:focus-visible {
  outline: 2px solid var(--live); outline-offset: 2px; }

/* data-tick flash (spec §2.6) — cyan-tinted, never green */
.pu-tick { animation: pu-tick var(--t-data) ease-out; }
@keyframes pu-tick { 0% { background-color: rgba(61,217,198,.14); } 100% { background-color: transparent; } }
@media (prefers-reduced-motion: reduce) { .pu-tick, .pu-dot.pulse { animation: none; } }

/* unmigrated-page marker (spec §4 blast-radius) */
.pre-pulse-chip { font-family: var(--font-mono); font-size: 9.5px; letter-spacing: .08em;
  text-transform: uppercase; color: #5a6472; border: 1px solid var(--hair); border-radius: 3px;
  padding: 1px 5px; margin-left: 8px; vertical-align: 2px; }
```

- [ ] **Step 6: Run the test to verify it passes**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: PASS (6 tests).

- [ ] **Step 7: Commit**

```bash
git -C /Users/dro/rice/sibyl-redesign add src/sibyl/monitoring/static/portal/css/portal.css tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-redesign commit -m "feat(dashboard): Pulse Wave-0 tokens + shared component CSS — semantic color law, legacy hues re-pointed, zero geometry changes"
```

---

### Task 2: `js/widgets/dom.js` — shared DOM builders

**Files:**
- Create: `src/sibyl/monitoring/static/portal/js/widgets/dom.js`
- Modify: `src/sibyl/monitoring/static/portal/index.html` (script block at lines 167–174)
- Test: `tests/unit/monitoring/test_portal_pulse_system.py` (extend)

**Interfaces:**
- Produces: `SibylWidgets.dom.el(tag, opts, kids) -> HTMLElement` (opts: `{cls, text, title, style, attrs}`), `SibylWidgets.dom.svgEl(tag, attrs) -> SVGElement`, `SibylWidgets.dom.freshChip(ageSeconds, {warnS, staleS}) -> HTMLElement` (the spec §2.4 `W.Freshness` chip: label = `App.fmtAge(age)`, class `pu-pill ok|accruing|fail` by threshold).
- Consumes: Task 1's `.pu-pill` classes; `window.SibylPortal.fmtAge` (already in portal.js).

- [ ] **Step 1: Extend the content-contract test**

Append to `tests/unit/monitoring/test_portal_pulse_system.py`:

```python
class TestDomModule:
    def test_dom_js_registers_namespace(self):
        js = _read("js/widgets/dom.js")
        assert "window.SibylWidgets.dom" in js
        for fn in ("function el(", "function svgEl(", "function freshChip("):
            assert fn in js, f"dom.js missing {fn}"
        # lint-safe: builders must not use innerHTML
        assert "innerHTML" not in js

    def test_dom_js_loaded_before_spark_and_widgets(self):
        html = _read("index.html")
        i_dom = html.index("js/widgets/dom.js")
        i_spark = html.index("js/widgets/spark.js")
        i_stat = html.index("js/widgets/stat-card.js")
        assert i_dom < i_spark < i_stat
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py::TestDomModule -q`
Expected: FAIL — `FileNotFoundError` on `js/widgets/dom.js`.

- [ ] **Step 3: Create `dom.js`**

```javascript
/* dom — lint-safe DOM builders shared by Pulse-migrated pages (Wave 0).
 * Usage: const { el, svgEl, freshChip } = SibylWidgets.dom;
 *
 * el() sets textContent (auto-escapes) — no innerHTML sinks, which is why
 * migrated pages shrink the check_innerhtml_escapes.py baseline instead of
 * growing it. Extracted verbatim from pages/pulse.html (PR #1260).
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  function el(tag, o, kids) {
    const n = document.createElement(tag);
    o = o || {};
    if (o.cls) n.className = o.cls;
    if (o.text != null) n.textContent = String(o.text);
    if (o.title) n.title = o.title;
    if (o.style) n.style.cssText = o.style;
    if (o.attrs) for (const k in o.attrs) n.setAttribute(k, o.attrs[k]);
    (kids || []).forEach(c => { if (c) n.appendChild(c); });
    return n;
  }

  const svgNS = "http://www.w3.org/2000/svg";
  function svgEl(tag, attrs) {
    const n = document.createElementNS(svgNS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    return n;
  }

  /* freshChip — spec §2.4 W.Freshness: age → labeled pill.
   * ok (cyan) under warnS, accruing (amber) under staleS, fail (red) past
   * staleS. Label via SibylPortal.fmtAge when available; absolute age in
   * title. Color never sole signal: the label IS the age. */
  function freshChip(ageSeconds, opts) {
    opts = opts || {};
    const warnS = opts.warnS != null ? opts.warnS : 120;
    const staleS = opts.staleS != null ? opts.staleS : 600;
    const App = window.SibylPortal;
    const label = (ageSeconds == null || isNaN(ageSeconds)) ? "—"
      : (App && App.fmtAge ? App.fmtAge(ageSeconds) : Math.round(ageSeconds) + "s");
    const cls = (ageSeconds == null || isNaN(ageSeconds)) ? "mute"
      : ageSeconds < warnS ? "ok" : ageSeconds < staleS ? "accruing" : "fail";
    return el("span", { cls: "pu-pill " + cls, text: label,
      title: ageSeconds == null ? "no timestamp" : Math.round(ageSeconds) + "s old" });
  }

  window.SibylWidgets.dom = { el: el, svgEl: svgEl, freshChip: freshChip };
})();
```

- [ ] **Step 4: Wire into `index.html`**

At line 167 (before `line-chart.js`), insert:

```html
  <script src="/static/js/widgets/dom.js"></script>
  <script src="/static/js/widgets/spark.js"></script>
```

(spark.js is created in Task 3; the tag order is settled here once so index.html is touched a single time. The file 404s harmlessly for the minutes between Task 2 and Task 3 commits — acceptable inside one PR branch.)

- [ ] **Step 5: Syntax + tests**

Run: `node --check /Users/dro/rice/sibyl-redesign/src/sibyl/monitoring/static/portal/js/widgets/dom.js`
Expected: silent exit 0.
Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: `TestDomModule::test_dom_js_registers_namespace` PASS; `test_dom_js_loaded_before_spark_and_widgets` PASS (string `js/widgets/spark.js` exists in index.html even though the file lands in Task 3).

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-redesign add src/sibyl/monitoring/static/portal/js/widgets/dom.js src/sibyl/monitoring/static/portal/index.html tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-redesign commit -m "feat(dashboard): shared lint-safe DOM builders (SibylWidgets.dom) + freshness chip"
```

---

### Task 3: `js/widgets/spark.js` — shared sparkline + maturity rail

**Files:**
- Create: `src/sibyl/monitoring/static/portal/js/widgets/spark.js`
- Test: `tests/unit/monitoring/test_portal_pulse_system.py` (extend)

**Interfaces:**
- Consumes: `SibylWidgets.dom.el/svgEl` (Task 2).
- Produces: `SibylWidgets.Sparkline.sparkline(values, {color, threshold}) -> SVGElement` and `SibylWidgets.Sparkline.rail(nObs, floor, {done}) -> HTMLElement`. Signatures identical to pulse.html's locals so Task 5 is a pure swap. **Name is `Sparkline` — `SibylWidgets.Spark` is taken by line-chart.js.**

- [ ] **Step 1: Extend the test**

```python
class TestSparkModule:
    def test_spark_js_registers_namespace(self):
        js = _read("js/widgets/spark.js")
        assert "window.SibylWidgets.Sparkline" in js
        assert "function sparkline(" in js and "function rail(" in js
        assert "innerHTML" not in js

    def test_spark_does_not_shadow_linechart(self):
        js = _read("js/widgets/spark.js")
        assert "SibylWidgets.Spark =" not in js  # line-chart.js owns .Spark

    def test_threshold_line_uses_breach_hue(self):
        js = _read("js/widgets/spark.js")
        assert "#E5534B" in js  # threshold dash stays breach-red
```

- [ ] **Step 2: Run to verify it fails**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py::TestSparkModule -q`
Expected: FAIL — file not found.

- [ ] **Step 3: Create `spark.js`**

```javascript
/* Sparkline — minimal polyline sparkline + maturity rail (Wave 0).
 * Usage: const { sparkline, rail } = SibylWidgets.Sparkline;
 * Distinct from SibylWidgets.Spark (line-chart.js), the full chart widget:
 * this one is a 200×44 glanceable strip with an optional threshold dash
 * and an emphasized endpoint. Extracted verbatim from pages/pulse.html.
 * Requires js/widgets/dom.js loaded first (index.html order guarantees it).
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};
  const dom = window.SibylWidgets.dom;

  function sparkline(values, opts) {
    opts = opts || {};
    const W = 200, H = 44, pad = 3;
    const svg = dom.svgEl("svg", { viewBox: "0 0 " + W + " " + H, preserveAspectRatio: "none" });
    const nums = (values || []).filter(v => typeof v === "number" && !isNaN(v));
    if (!nums.length) return svg;
    let lo = Infinity, hi = -Infinity;
    for (const v of nums) { if (v < lo) lo = v; if (v > hi) hi = v; }
    if (opts.threshold != null) { lo = Math.min(lo, opts.threshold); hi = Math.max(hi, opts.threshold); }
    if (hi - lo < 1e-9) { hi = lo + 1; lo = lo - 1; }
    const y = (v) => H - pad - ((v - lo) / (hi - lo)) * (H - 2 * pad);
    const x = (i) => pad + (i / Math.max(1, nums.length - 1)) * (W - 2 * pad);
    if (opts.threshold != null) {
      svg.appendChild(dom.svgEl("line", { x1: 0, y1: y(opts.threshold), x2: W, y2: y(opts.threshold),
        stroke: "#E5534B", "stroke-width": "1", "stroke-dasharray": "4 3", opacity: "0.6" }));
    }
    const pts = nums.map((v, i) => x(i).toFixed(1) + "," + y(v).toFixed(1)).join(" ");
    svg.appendChild(dom.svgEl("polyline", { points: pts, fill: "none", stroke: opts.color || "#3DD9C6", "stroke-width": "1.6" }));
    const last = nums.length - 1;
    svg.appendChild(dom.svgEl("circle", { cx: x(last).toFixed(1), cy: y(nums[last]).toFixed(1), r: "2.4", fill: opts.color || "#3DD9C6" }));
    return svg;
  }

  function rail(nObs, floor, opts) {
    opts = opts || {};
    const pct = Math.min(100, Math.round(((nObs || 0) / (floor || 30)) * 100));
    const track = dom.el("div", { cls: "pu-track" + (opts.done ? " done" : "") }, [
      dom.el("i", { style: "width:" + pct + "%" }),
    ]);
    return dom.el("div", { cls: "pu-rail" }, [track]);
  }

  window.SibylWidgets.Sparkline = { sparkline: sparkline, rail: rail };
})();
```

- [ ] **Step 4: Syntax + tests**

Run: `node --check /Users/dro/rice/sibyl-redesign/src/sibyl/monitoring/static/portal/js/widgets/spark.js`
Expected: exit 0.
Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git -C /Users/dro/rice/sibyl-redesign add src/sibyl/monitoring/static/portal/js/widgets/spark.js tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-redesign commit -m "feat(dashboard): shared sparkline + maturity rail (SibylWidgets.Sparkline)"
```

---

### Task 4: Shell reskin + `pre-pulse` chip

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/js/portal.js` (`navigate()` at line 257; `this.state.page = page` at 267)
- Modify: `src/sibyl/monitoring/static/portal/css/portal.css` (sidebar `.nav-group-label` rule — locate with `grep -n "nav-group" css/portal.css`)
- Test: `tests/unit/monitoring/test_portal_pulse_system.py` (extend)

**Interfaces:**
- Produces: `const PULSE_MIGRATED = new Set(["pulse"]);` in portal.js — **each Wave 1–4 page PR adds its slug here**; the chip disappears per page as waves land.
- Consumes: `.pre-pulse-chip` CSS (Task 1).

- [ ] **Step 1: Extend the test**

```python
class TestShell:
    def test_pulse_migrated_set_exists(self):
        js = _read("js/portal.js")
        assert "PULSE_MIGRATED" in js
        assert '"pulse"' in js.split("PULSE_MIGRATED", 1)[1][:200]

    def test_navigate_injects_pre_pulse_chip(self):
        js = _read("js/portal.js")
        assert "pre-pulse-chip" in js

    def test_sidebar_group_labels_eyebrowed(self):
        css = _read("css/portal.css")
        # group labels adopt the eyebrow letterspacing treatment
        seg = css.split(".nav-group-label", 1)[1].split("}", 1)[0]
        assert "letter-spacing" in seg
```

- [ ] **Step 2: Run to verify failure**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py::TestShell -q`
Expected: `test_pulse_migrated_set_exists` and `test_navigate_injects_pre_pulse_chip` FAIL. (`test_sidebar_group_labels_eyebrowed` may already pass if the label rule has letter-spacing — verify against the real rule and, if it passes pre-change, strengthen the assertion to the new value you set, e.g. `letter-spacing: 0.16em`.)

- [ ] **Step 3: Add the migrated-set + chip to `navigate()`**

In `portal.js`, immediately above `async navigate(page, opts) {` (line 257) add:

```javascript
    // Wave 0 (spec §4 blast-radius): pages migrated to the Pulse design
    // system. Unmigrated pages get a muted "pre-pulse" chip beside their
    // title so mixed-era color semantics are self-identifying. Each wave
    // page PR adds its slug; the set (and chip) disappear at Wave 4 end.
```

Then inside `navigate()`, after the page content has been injected and `this.state.page = page;` executed (line ~267), add:

```javascript
      const PULSE_MIGRATED = new Set(["pulse"]);
      if (!PULSE_MIGRATED.has(page)) {
        const t = document.querySelector("#page-root .page-title");
        if (t && !t.querySelector(".pre-pulse-chip")) {
          const chip = document.createElement("span");
          chip.className = "pre-pulse-chip";
          chip.textContent = "pre-pulse";
          chip.title = "This page has not been migrated to the Pulse design system yet — legacy color semantics apply.";
          t.appendChild(chip);
        }
      }
```

**Placement caveat for the implementer:** the injection must run *after* the fragment lands in `#page-root` (the `.page-title` node comes from the fetched fragment). Read `navigate()` and place the block after the `innerHTML` assignment/script re-injection completes, not before the fetch. If `navigate()` sets content asynchronously, append the block right after the content-injection statement.

- [ ] **Step 4: Eyebrow the sidebar group labels**

The rule is `.sidebar .nav-group-label` at `css/portal.css:218` (verified 2026-07-11). Re-type it — color/type declarations only; keep its existing geometry declarations (margins/padding) verbatim, merging these in:

```css
.sidebar .nav-group-label {
  /* …existing geometry lines stay… */
  font-family: var(--font-mono);
  font-size: 9.5px;
  letter-spacing: 0.16em;
  text-transform: uppercase;
  color: #5a6472;
}
```

- [ ] **Step 5: Syntax + tests**

Run: `node --check /Users/dro/rice/sibyl-redesign/src/sibyl/monitoring/static/portal/js/portal.js`
Expected: exit 0.
Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-redesign add src/sibyl/monitoring/static/portal/js/portal.js src/sibyl/monitoring/static/portal/css/portal.css tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-redesign commit -m "feat(dashboard): shell eyebrow labels + pre-pulse chip on unmigrated pages"
```

---

### Task 5: pulse.html dogfoods the shared system

**Files:**
- Modify: `src/sibyl/monitoring/static/portal/pages/pulse.html`
- Test: `tests/unit/monitoring/test_portal_pulse_system.py` (extend)

**Interfaces:**
- Consumes: `SibylWidgets.dom` (Task 2), `SibylWidgets.Sparkline` (Task 3), shared `.pu-*` classes (Task 1).

- [ ] **Step 1: Extend the test**

```python
class TestPulseDogfood:
    def test_pulse_no_local_builder_copies(self):
        page = _read("pages/pulse.html")
        for local in ("function el(", "function svgEl(", "function sparkline(", "function rail("):
            assert local not in page, f"pulse.html still defines local {local}"
        assert "SibylWidgets.dom" in page
        assert "SibylWidgets.Sparkline" in page

    def test_pulse_scoped_css_deduplicated(self):
        page = _read("pages/pulse.html")
        # the de-scoped shared classes must no longer be redefined locally
        for dup in (".pu-pill {", ".pu-tile {", ".pu-hero {", ".pu-track {",
                    ".pu-card {", ".pu-money {", ".pu-ops {"):
            assert ("#pulse-root " + dup) not in page, f"duplicated shared CSS: {dup}"
```

- [ ] **Step 2: Run to verify failure**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py::TestPulseDogfood -q`
Expected: both FAIL.

- [ ] **Step 3: Swap the locals for the shared modules**

In `pages/pulse.html` `<script>`, replace the local definitions (lines 116–133 `el`/`svgEl` and 143–174 `sparkline`/`rail`) with:

```javascript
  /* Wave 0: shared builders (js/widgets/dom.js + spark.js) — the local
   * copies this page originally shipped with were extracted verbatim. */
  const { el, svgEl } = window.SibylWidgets.dom;
  const { sparkline, rail } = window.SibylWidgets.Sparkline;
```

Everything downstream (`renderSkill`, `renderFlywheel`, `renderMoney`, `renderOps`, `renderHero`, `boot`) is untouched — the signatures are identical.

- [ ] **Step 4: Drop the duplicated scoped CSS**

In the `<style>` block, delete every rule that Task 1 promoted to portal.css (`.pu-hero`, `.pu-state`, `.pu-substate`, `.pu-hero-right`, `.pu-cd`, `.pu-dot` + keyframes, `.pu-pill.*`, `.pu-sm`, `.pu-tile.*`, `.pu-rail`, `.pu-track`, `.pu-strip`, `.pu-card`, `.pu-funnel`, `.pu-caveat`, `.pu-big`, `.pu-sub`, `.pu-money`, `.pu-m.*`, `.pu-ops`, `.pu-empty`). Keep only what stays page-private:

```html
<style>
  /* Pulse — page-private layout; all .pu-* components live in portal.css (Wave 0). */
  #pulse-root { display: flex; flex-direction: column; gap: 14px; }
  #pulse-root .pu-band-label { font-family: var(--font-mono); font-size: 10.5px; letter-spacing: .16em;
    text-transform: uppercase; color: #5a6472; margin: 6px 0 10px; display: flex; align-items: center; gap: 10px; }
  #pulse-root .pu-band-label::after { content: ""; flex: 1; height: 1px; background: var(--hair); }
  #pulse-root .pu-band-label .note { letter-spacing: 0; text-transform: none; font-size: 11px; color: var(--muted); }
  #pulse-root .pu-mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  #pulse-root .pu-state { color: var(--accrue); }  /* hero state color is page-semantic */
</style>
```

(`.pu-band-label` stays local because Task 1 introduced `.pu-eyebrow` as the shared equivalent — pulse migrates to `.pu-eyebrow` here: in the three band-label `<div>`s, change `class="pu-band-label"` → `class="pu-eyebrow"` and delete the local `.pu-band-label` rules, keeping only `#pulse-root`, `.pu-mono`, and `.pu-state` overrides.)

Final local style block after that simplification:

```html
<style>
  /* Pulse — page-private bits; all shared .pu-* components live in portal.css (Wave 0). */
  #pulse-root { display: flex; flex-direction: column; gap: 14px; }
  #pulse-root .pu-mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
  #pulse-root .pu-state { color: var(--accrue); }
</style>
```

And update the markup: `pu-band-label` → `pu-eyebrow` (3 occurrences, lines 93/99/104).

- [ ] **Step 5: Lint + tests**

Run: `cd /Users/dro/rice/sibyl-redesign && uv run python scripts/check_innerhtml_escapes.py && uv run python scripts/check_portal_pages_drift.py && uv run pytest tests/unit/monitoring/test_portal_pulse_system.py -q`
Expected: lints green (baseline unchanged — pulse never had innerHTML sinks), all tests PASS.

- [ ] **Step 6: Commit**

```bash
git -C /Users/dro/rice/sibyl-redesign add src/sibyl/monitoring/static/portal/pages/pulse.html tests/unit/monitoring/test_portal_pulse_system.py
git -C /Users/dro/rice/sibyl-redesign commit -m "refactor(dashboard): pulse.html dogfoods the shared design system — local builders + scoped CSS deleted"
```

---

### Task 6: Full-gate verification + PR

**Files:** none new — verification + PR only.

- [ ] **Step 1: Full local CI mirror**

Run: `cd /Users/dro/rice/sibyl-redesign && just pre-push`
Expected: ruff/mypy/pytest-on-diff/config-validate/OpenAPI-drift all green (~2 min). The new pytest file runs in the diff-scoped test pass.

- [ ] **Step 2: Local render smoke (Mac dashboard or gmk)**

Serve the branch locally (`just dev-up` if not running) or rely on the deploy-time check. Load `http://127.0.0.1:8271/#pulse` in a browser: Pulse must render identically to production (hero, 8 skill tiles, 3 flywheel cards, money band, ops strip). Then load `#live` and confirm (a) the page renders with the re-pointed hues (ARMED-style `.badge.good` chips now cyan), (b) the muted `pre-pulse` chip appears beside the page title, (c) no layout shift (row heights/paddings unchanged).

- [ ] **Step 3: 22-page screenshot sweep (spec §4 blast-radius rule)**

From the controller session: navigate all 22 pages in the browser and screenshot each, comparing against the pre-Wave-0 traversal set captured 2026-07-10. Diff criterion: hue changes are EXPECTED (that's the point); any *layout* difference (wrapping, overflow, clipped tables) is a Wave-0 bug — fix before PR.

- [ ] **Step 4: Draft PR**

```bash
git -C /Users/dro/rice/sibyl-redesign push -u origin claude/redesign-2026-07-10
cd /Users/dro/rice/sibyl-redesign && gh pr create --draft --title "feat(dashboard): Pulse Wave 0 — design system (tokens, shared builders, widget+shell skin, pulse dogfood)" --body-file /tmp/wave0_pr_body.md
```

(Write the body file first with the Write tool: summary, spec link, the zero-geometry guarantee, the 22-page screenshot-sweep result, and the note that `--green` now equals the reserved `#2BD97C` so nothing renders confirmed-green until a page deliberately uses it.)

Panel review → operator merge (per standing rule) → gmk deploy → visual-audit `--write-baseline` re-baseline happen at the controller level after this plan completes.

---

## Self-Review

- **Spec coverage:** §2.1 tokens+law → Task 1; §2.2 type jumps → Task 1 (`--fs-big/verdict/section`); §2.3 spacing → carried by `.pu-*` classes (Task 1); §2.4 components → Tasks 1–3 (`W.Empty`/`W.Error` = existing `App.renderEmpty/renderError`, restyled by token re-point — no new component needed; `W.Tooltip` = existing `title` + `table.dense .truncate`, satisfied-by-existing; `W.Freshness` = `freshChip`, Task 2); §2.5 interaction states → Task 1 (`:focus-visible` rules); §2.6 motion → Task 1 (`--t-*`, `.pu-tick`, reduced-motion); §2.8 z-ladder → Task 1; §4 Wave-0 table rows → Tasks 1 (css), 2 (dom.js), 3 (spark.js), 4 (shell), 5 (pulse dogfood); §4 blast-radius (geometry freeze, screenshot sweep, pre-pulse chip) → Tasks 1/4/6. `stat-card.js`/`table.js` "Pulse skin" lands via CSS (Task 1) — their JS needs no edit; §2.7 formatting contract binds Wave 1–4 pages, no Wave-0 artifact.
- **Placeholders:** none — every step carries the code or the exact command.
- **Type consistency:** `SibylWidgets.dom.{el,svgEl,freshChip}` (Tasks 2→3→5), `SibylWidgets.Sparkline.{sparkline,rail}` (Tasks 3→5), `.pu-*` class names identical across Task 1 CSS / Task 5 markup / test strings. `--warn-c` used consistently (the bare `.warn` class name was taken).
- **Known judgment calls encoded:** legacy token *values* re-pointed (panel: kill mixed-era color divergence at Wave 0) while *names* survive; `.pos/.neg/.good/.bad` mapped to directional `--pnl-*` (digits), `.badge.good` to `--live` (pill) — the two halves of the color law.
