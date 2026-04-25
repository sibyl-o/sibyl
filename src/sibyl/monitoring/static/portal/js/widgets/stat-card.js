/* StatCard — title + big number + delta + sparkline.
 * Usage: SibylWidgets.StatCard.render(rootEl, opts);
 * opts: { title, value, delta, deltaPct, valueClass, sparkData }
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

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
    svgEl.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svgEl.innerHTML = `
      <polyline fill="none" stroke="${stroke}" stroke-width="1.2" points="${pts}" />
    `;
  }

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const cls = opts.valueClass || "";
    root.classList.add("widget", "stat-card");
    root.innerHTML = `
      <div class="widget-header"><span class="title">${opts.title || ""}</span></div>
      <div class="widget-body">
        <div class="stat-row">
          <div class="stat-num ${cls}">${opts.value == null ? "—" : opts.value}</div>
          <div class="stat-delta ${cls}">${opts.delta == null ? "" : opts.delta}</div>
        </div>
        <div class="muted" style="font-size: 10.5px; margin-top: 2px;">${opts.subtitle || ""}</div>
        <svg class="stat-spark" preserveAspectRatio="none"></svg>
      </div>
    `;
    const svg = root.querySelector(".stat-spark");
    if (svg && opts.sparkData) renderSpark(svg, opts.sparkData);
  }

  window.SibylWidgets.StatCard = { render };
})();
