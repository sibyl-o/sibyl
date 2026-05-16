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

  function renderSpark(svgEl, data) {
    if (!data || data.length < 2) return;
    const w = 100, h = 24;
    const min = Math.min.apply(null, data);
    const max = Math.max.apply(null, data);
    const range = (max - min) || 1;
    const xs = data.map((_, i) => (i / (data.length - 1)) * w);
    const ys = data.map(v => h - ((v - min) / range) * (h - 2) - 1);
    const pts = xs.map((x, i) => `${x.toFixed(1)},${ys[i].toFixed(1)}`).join(" ");
    const last = data[data.length - 1];
    const first = data[0];
    const stroke = last >= first ? "#00d68f" : "#ff3d71";
    // `pts` and `stroke` are internally computed from the data array;
    // neither is operator-controlled. Safe to interpolate without escape.
    svgEl.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svgEl.innerHTML = `
      <polyline fill="none" stroke="${stroke}" stroke-width="1.2" points="${pts}" />
    `;
  }

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const cls = safeClassName(opts.valueClass);
    const title = escapeText(opts.title);
    const value = opts.value == null ? "—" : escapeText(opts.value);
    const delta = opts.delta == null ? "" : escapeText(opts.delta);
    const subtitle = escapeText(opts.subtitle);
    root.classList.add("widget", "stat-card");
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
