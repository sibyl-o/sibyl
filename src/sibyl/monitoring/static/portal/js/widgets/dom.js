/* dom — lint-safe DOM builders shared by Pulse-migrated pages (Wave 0).
 * Usage: const { el, svgEl, freshChip } = SibylWidgets.dom;
 *
 * el() sets textContent (auto-escapes) — safe-by-construction string insertion,
 * which is why migrated pages shrink the HTML-escaping baseline instead of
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
    // Coerce truthy non-Node kids to text nodes instead of letting
    // appendChild throw: a single string/number kid otherwise kills the
    // caller's whole render pass ("parameter 1 is not of type 'Node'" —
    // the 2026-07-12 tomorrow-page blank). Text-node coercion keeps the
    // safe-by-construction escaping semantics (never raw HTML insertion).
    (kids || []).forEach(c => {
      if (c) n.appendChild(c instanceof Node ? c : document.createTextNode(String(c)));
    });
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
      title: (ageSeconds == null || isNaN(ageSeconds)) ? "no timestamp" : Math.round(ageSeconds) + "s old" });
  }

  window.SibylWidgets.dom = { el: el, svgEl: svgEl, freshChip: freshChip };
})();
