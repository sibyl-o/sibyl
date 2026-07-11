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
