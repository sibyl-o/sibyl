/* StatCard — title + big number + delta + sparkline.
 * Usage: SibylWidgets.StatCard.render(rootEl, opts);
 * opts: { title, value, delta, deltaPct, valueClass, sparkData, subtitle }
 *
 * Stored-XSS hardening (ADR-006 C2 / audit 2026-05-14 W4 §C-4): every
 * caller-supplied string is escaped before interpolation into innerHTML.
 * Previously `delta` flowed straight from operator-typed audit-trail
 * reasons into the DOM, which the audit identified as a stored-XSS sink
 * (operator types `<img onerror=…>` → halt_file persists → next visit
 * executes). CSP nonce blocks `<script>` injection but not image/svg/CSS
 * exfil sinks. `valueClass` is name-safed via a strict allowlist regex
 * since it lands inside a `class="..."` attribute.
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  // ── XSS-safe helpers ───────────────────────────────────────────────
  // `escapeText` for content interpolated into element bodies; encodes
  // the five HTML special characters. Sufficient for innerHTML insertion
  // outside attribute contexts.
  function escapeText(s) {
    if (s == null) return "";
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  // `safeClassName` for the `valueClass` opt which lands inside a
  // class="..." attribute. Allowlist: letters, digits, hyphen, underscore,
  // space (to allow multi-class strings). Anything else → empty string,
  // so a malicious `valueClass` can't break out of the attribute.
  function safeClassName(s) {
    if (s == null) return "";
    return String(s).replace(/[^A-Za-z0-9_\- ]/g, "");
  }

  // renderSpark delegates to the shared SibylWidgets.Spark (line-chart.js).
  // line-chart.js must be loaded before stat-card.js for this to resolve,
  // but both are in the same <script> block in index.html so order is
  // deterministic. Fallback: if Spark hasn't loaded yet, skip gracefully.
  function renderSpark(svgEl, data) {
    var Spark = window.SibylWidgets && window.SibylWidgets.Spark;
    if (Spark) {
      Spark.render(svgEl, { data: data });
    }
    // If Spark is unavailable (e.g. standalone stat-card test page), no-op.
  }

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const cls = safeClassName(opts.valueClass);
    const title = escapeText(opts.title);
    const value = opts.value == null ? "—" : escapeText(opts.value);
    const delta = opts.delta == null ? "" : escapeText(opts.delta);
    const subtitle = escapeText(opts.subtitle);
    // A11Y-STATTILE-04: stat-card roots get role="group" + aria-label so
    // screen readers announce the tile as a named group (e.g. "NAV group").
    // Additive only — no semantic regression.
    root.classList.add("widget", "stat-card");
    root.setAttribute("role", "group");
    if (opts.title) root.setAttribute("aria-label", String(opts.title));
    root.innerHTML = `
      <div class="widget-header"><span class="title">${title}</span></div>
      <div class="widget-body">
        <div class="stat-row">
          <div class="stat-num ${cls}">${value}</div>
          <div class="stat-delta ${cls}">${delta}</div>
        </div>
        <div class="muted" style="font-size: 10.5px; margin-top: 2px;">${subtitle}</div>
        <svg class="stat-spark" preserveAspectRatio="none"></svg>
      </div>
    `;
    const svg = root.querySelector(".stat-spark");
    if (svg && opts.sparkData) renderSpark(svg, opts.sparkData);
  }

  window.SibylWidgets.StatCard = { render };
})();
