/* LineChart — dependency-free inline-SVG multi-series line/area chart.
 * Usage: SibylWidgets.LineChart.render(mountEl, opts)
 *
 * opts: {
 *   series: Array<{
 *     points: Array<[x, y] | {x, y}>,  // x = numeric (ms timestamp or ordinal)
 *     color?: string,                   // CSS color, defaults to palette rotation
 *     label?: string,                   // legend label
 *     area?:  bool,                     // fill under the line (default false)
 *   }>,
 *   threshold?: {
 *     value: number,                    // y-value for horizontal dashed line
 *     color?: string,                   // default #cc3333
 *     label?: string,                   // text near right edge
 *   },
 *   width?:   number,  // SVG logical width  (default 600)
 *   height?:  number,  // SVG logical height (default 200)
 *   padL?:    number,  // left pad for y-axis labels (default 36)
 *   padR?:    number,  // right pad (default 8)
 *   padT?:    number,  // top pad (default 12)
 *   padB?:    number,  // bottom pad for x-axis labels (default 28)
 *   yMin?:    number,  // force y-axis lower bound (otherwise auto)
 *   yMax?:    number,  // force y-axis upper bound (otherwise auto)
 *   formatX?: function(x) -> string,   // x-axis tick label formatter
 *   formatY?: function(y) -> string,   // y-axis tick label formatter
 *   noDataMsg?: string,                // message shown for empty/short data
 * }
 *
 * Graceful degradation: empty or single-point series → "no data" message,
 * no throw. Series with fewer than 2 points are silently skipped.
 *
 * Visual language matches the existing portal charts (alpha-health.html:248-330):
 *   palette, stroke widths, axis label font-size, threshold style.
 *
 * CSP note: `script-src 'self'` blocks Chart.js/uPlot CDN links. This widget
 * uses only document.createElementNS — no CDN, no eval, no inline event attrs.
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  // ── constants ──────────────────────────────────────────────────────────────
  var NS = "http://www.w3.org/2000/svg";

  // Default series colour palette — matches alpha-health.html line colours.
  var DEFAULT_PALETTE = [
    "#4a9eff", // blue
    "#22c55e", // green
    "#fbbf24", // amber
    "#f97316", // orange
    "#a78bfa", // purple
    "#00d68f", // teal (portal --green)
    "#ff3d71", // red  (portal --red)
  ];

  var DEFAULT_THRESHOLD_COLOR = "#cc3333";

  // ── helpers ────────────────────────────────────────────────────────────────
  function svgEl(tag) {
    return document.createElementNS(NS, tag);
  }

  /** Normalise a point from [x,y] | {x,y} to {x, y}. */
  function pt(p) {
    if (Array.isArray(p)) return { x: p[0], y: p[1] };
    return { x: p.x, y: p.y };
  }

  /** Set multiple attributes on a SVG element in one call. */
  function attrs(el, map) {
    for (var k in map) el.setAttribute(k, String(map[k]));
    return el;
  }

  function defaultFormatY(v) {
    // 2 sig figs for small values (<10), otherwise integer-ish rounding.
    if (Math.abs(v) < 10) return v.toFixed(2);
    return v.toFixed(0);
  }

  function defaultFormatX(v) {
    // Heuristic: values > 1e10 look like ms timestamps.
    if (v > 1e10) {
      var d = new Date(v);
      return (d.getMonth() + 1) + "/" + d.getDate();
    }
    return String(v);
  }

  // ── Spark (exported standalone for stat-card + topbar sparkline) ───────────
  /**
   * Spark.render(mountEl, opts)
   * opts: {
   *   data:   number[],  // raw y-values (uniform x spacing assumed)
   *   color?: string,    // stroke color; defaults to trend-based green/red
   *   width?: number,    // SVG width  (default 100)
   *   height?: number,   // SVG height (default 24)
   *   strokeWidth?: number, // (default 1.2)
   * }
   * Replaces the private `renderSpark` in stat-card.js.
   * Graceful: <2 points → no-op (leaves the SVG element empty).
   */
  function sparkRender(svgEl, opts) {
    opts = opts || {};
    var data = opts.data || [];
    if (!data || data.length < 2) return;
    var w = opts.width || 100;
    var h = opts.height || 24;
    var sw = opts.strokeWidth || 1.2;
    var min = Math.min.apply(null, data);
    var max = Math.max.apply(null, data);
    var range = (max - min) || 1;
    var xs = data.map(function (_, i) { return (i / (data.length - 1)) * w; });
    var ys = data.map(function (v) { return h - ((v - min) / range) * (h - 2) - 1; });
    var pts = xs.map(function (x, i) { return x.toFixed(1) + "," + ys[i].toFixed(1); }).join(" ");
    var stroke = opts.color;
    if (!stroke) {
      // Auto-colour by trend (last vs first).
      stroke = data[data.length - 1] >= data[0] ? "#00d68f" : "#ff3d71";
    }
    svgEl.setAttribute("viewBox", "0 0 " + w + " " + h);
    // Build the polyline with DOM ops (avoids innerHTML for SVG in some IE/Edge compat).
    var poly = document.createElementNS(NS, "polyline");
    attrs(poly, { fill: "none", stroke: stroke, "stroke-width": String(sw), points: pts });
    svgEl.replaceChildren ? svgEl.replaceChildren(poly) : (function () {
      while (svgEl.firstChild) svgEl.removeChild(svgEl.firstChild);
      svgEl.appendChild(poly);
    }());
  }

  // ── LineChart ──────────────────────────────────────────────────────────────
  // Module-level counter so each render() call gets a document-unique clipPath id.
  var _clipSeq = 0;

  /**
   * LineChart.render(mountEl, opts)
   *
   * Clears mountEl and renders a full multi-series SVG chart.
   *
   * Returns the SVG element (for callers that want to append it themselves),
   * or null if the data was empty (the "no data" message is still mounted).
   */
  function lineChartRender(mount, opts) {
    if (!mount) return null;
    opts = opts || {};

    var W    = opts.width  || 600;
    var H    = opts.height || 200;
    var padL = opts.padL   != null ? opts.padL : 36;
    var padR = opts.padR   != null ? opts.padR : 8;
    var padT = opts.padT   != null ? opts.padT : 12;
    var padB = opts.padB   != null ? opts.padB : 28;
    var fmtX = opts.formatX || defaultFormatX;
    var fmtY = opts.formatY || defaultFormatY;
    var noDataMsg = opts.noDataMsg || "No data";
    var threshold = opts.threshold || null;
    var rawSeries = opts.series || [];

    // Normalise series + filter out those with < 2 points.
    var series = rawSeries.map(function (s, i) {
      var points = (s.points || []).map(pt);
      return {
        points: points,
        color: s.color || DEFAULT_PALETTE[i % DEFAULT_PALETTE.length],
        label: s.label || "",
        area: !!s.area,
      };
    }).filter(function (s) { return s.points.length >= 2; });

    // Clear the mount.
    if (mount.replaceChildren) {
      mount.replaceChildren();
    } else {
      while (mount.firstChild) mount.removeChild(mount.firstChild);
    }

    // No-data guard.
    if (series.length === 0) {
      var msg = document.createElement("div");
      msg.className = "muted";
      msg.style.cssText = "font-size:11px;padding:8px;";
      msg.textContent = noDataMsg;
      mount.appendChild(msg);
      return null;
    }

    // ── Compute global x/y extents ──────────────────────────────────────────
    var allX = [], allY = [];
    series.forEach(function (s) {
      s.points.forEach(function (p) { allX.push(p.x); allY.push(p.y); });
    });
    if (threshold != null) allY.push(threshold.value);

    var xMin = Math.min.apply(null, allX);
    var xMax = Math.max.apply(null, allX);
    var rawYMin = Math.min.apply(null, allY);
    var rawYMax = Math.max.apply(null, allY);

    // Pad y slightly so extreme points/threshold aren't clipped to the edge.
    var yPad = (rawYMax - rawYMin) * 0.08 || 0.02;
    var yMin = opts.yMin != null ? opts.yMin : rawYMin - yPad;
    var yMax = opts.yMax != null ? opts.yMax : rawYMax + yPad;

    var xSpan = (xMax - xMin) || 1;
    var ySpan = (yMax - yMin) || 1;

    // Pixel coordinate helpers.
    function xOf(v) { return padL + ((v - xMin) / xSpan) * (W - padL - padR); }
    function yOf(v) { return padT + (1 - (v - yMin) / ySpan) * (H - padT - padB); }

    // ── Build SVG ───────────────────────────────────────────────────────────
    var svg = svgEl("svg");
    attrs(svg, { width: W, height: H, viewBox: "0 0 " + W + " " + H });

    // Background rect (transparent — portal bg is set by parent CSS).
    // Clipping region so series don't bleed into the axis gutters.
    // Use a per-render unique id so multiple charts on the same page don't share
    // a clipPath definition (SVG url() resolution is document-scoped).
    var clipId = "lc-clip-" + (++_clipSeq);
    var defs = svgEl("defs");
    var clip = svgEl("clipPath");
    clip.setAttribute("id", clipId);
    var clipRect = svgEl("rect");
    attrs(clipRect, { x: padL, y: padT, width: W - padL - padR, height: H - padT - padB });
    clip.appendChild(clipRect);
    defs.appendChild(clip);
    svg.appendChild(defs);

    // ── Y-axis tick labels ──────────────────────────────────────────────────
    // Three ticks: min, mid, max — plus the threshold if present.
    var yTicks = [yMin, (yMin + yMax) / 2, yMax];
    if (threshold) yTicks.push(threshold.value);
    yTicks.forEach(function (v) {
      var t = svgEl("text");
      attrs(t, { x: padL - 3, y: yOf(v) + 3.5, "text-anchor": "end", fill: "#888", "font-size": "9" });
      t.textContent = fmtY(v);
      svg.appendChild(t);
    });

    // ── X-axis tick labels ──────────────────────────────────────────────────
    // 4 ticks spread evenly.
    var xTicks = [0, 1, 2, 3].map(function (i) { return xMin + (xSpan * i) / 3; });
    xTicks.forEach(function (v, i) {
      var t = svgEl("text");
      var anchor = i === 0 ? "start" : i === 3 ? "end" : "middle";
      attrs(t, {
        x: xOf(v),
        y: H - padB + 12,
        "text-anchor": anchor,
        fill: "#888",
        "font-size": "9",
      });
      t.textContent = fmtX(v);
      svg.appendChild(t);
    });

    // ── Threshold line ──────────────────────────────────────────────────────
    if (threshold) {
      var ty = yOf(threshold.value);
      var tcolor = threshold.color || DEFAULT_THRESHOLD_COLOR;
      var tline = svgEl("line");
      attrs(tline, {
        x1: padL, y1: ty, x2: W - padR, y2: ty,
        stroke: tcolor,
        "stroke-dasharray": "4,3",
        "stroke-width": "1",
      });
      svg.appendChild(tline);
      if (threshold.label) {
        var tlabel = svgEl("text");
        attrs(tlabel, {
          x: W - padR - 4,
          y: ty - 4,
          "text-anchor": "end",
          fill: tcolor,
          "font-size": "9",
        });
        tlabel.textContent = threshold.label;
        svg.appendChild(tlabel);
      }
    }

    // ── Series (area fills first, then lines, then labels) ──────────────────
    var clipRef = "url(#" + clipId + ")";

    // Area fills pass first (below the lines).
    series.forEach(function (s) {
      if (!s.area) return;
      var pts = s.points;
      var pathParts = ["M", xOf(pts[0].x).toFixed(1), yOf(pts[0].y).toFixed(1)];
      for (var i = 1; i < pts.length; i++) {
        pathParts.push("L", xOf(pts[i].x).toFixed(1), yOf(pts[i].y).toFixed(1));
      }
      // Close down to the baseline (yOf(yMin) = bottom of chart area).
      var baseline = yOf(yMin);
      pathParts.push("L", xOf(pts[pts.length - 1].x).toFixed(1), baseline.toFixed(1));
      pathParts.push("L", xOf(pts[0].x).toFixed(1), baseline.toFixed(1));
      pathParts.push("Z");
      var area = svgEl("path");
      attrs(area, { d: pathParts.join(" "), fill: s.color, "fill-opacity": "0.15", stroke: "none", "clip-path": clipRef });
      svg.appendChild(area);
    });

    // Lines.
    series.forEach(function (s) {
      var pts = s.points;
      var pointStr = pts
        .map(function (p) { return xOf(p.x).toFixed(1) + "," + yOf(p.y).toFixed(1); })
        .join(" ");
      var poly = svgEl("polyline");
      attrs(poly, { points: pointStr, fill: "none", stroke: s.color, "stroke-width": "1.4", "clip-path": clipRef });
      svg.appendChild(poly);
    });

    // Legend labels (stacked in the top-left of the chart area).
    series.forEach(function (s, i) {
      if (!s.label) return;
      var lab = svgEl("text");
      attrs(lab, {
        x: padL + 4,
        y: padT + 10 + i * 12,
        fill: s.color,
        "font-size": "10",
      });
      lab.textContent = s.label;
      svg.appendChild(lab);
    });

    mount.appendChild(svg);
    return svg;
  }

  // ── Exports ────────────────────────────────────────────────────────────────
  window.SibylWidgets.LineChart = { render: lineChartRender };

  // Spark is also exported standalone so portal.js / stat-card.js can share it.
  window.SibylWidgets.Spark = { render: sparkRender };
}());
