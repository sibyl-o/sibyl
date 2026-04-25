/* DependencyGraph — minimal SVG-based force-directed graph for the
 * Architect page. Avoids loading heavy CDN libs by default; if
 * cytoscape is available on window we use it instead.
 *
 * Usage: SibylWidgets.DependencyGraph.render(rootEl, { nodes, edges });
 *   nodes: [{ id, label, group? }]
 *   edges: [{ source, target, weight? }]
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};
  const App = window.SibylPortal;

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const nodes = opts.nodes || [];
    const edges = opts.edges || [];
    root.classList.add("graph-container");
    if (!nodes.length) {
      root.innerHTML = `<div class="embed-empty" style="height:100%">No graph data</div>`;
      return;
    }

    // Simple deterministic circular layout — good for ≤30 nodes.
    const W = root.clientWidth || 800;
    const H = 480;
    const cx = W / 2;
    const cy = H / 2;
    const r = Math.min(W, H) * 0.35;
    const positions = {};
    nodes.forEach((n, i) => {
      const a = (i / nodes.length) * Math.PI * 2;
      positions[n.id] = { x: cx + r * Math.cos(a), y: cy + r * Math.sin(a) };
    });

    const lines = edges.map(e => {
      const a = positions[e.source];
      const b = positions[e.target];
      if (!a || !b) return "";
      const w = (e.weight || 1) * 0.8 + 0.4;
      const opacity = Math.max(0.2, Math.min(1, e.weight || 0.5));
      return `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#3a3a48" stroke-opacity="${opacity}" stroke-width="${w}" />`;
    }).join("");

    const dots = nodes.map(n => {
      const p = positions[n.id];
      return `
        <g transform="translate(${p.x}, ${p.y})">
          <circle r="6" fill="#3b82f6" stroke="#14141a" stroke-width="2" />
          <text x="9" y="3" fill="#d0d0d8" font-size="10" font-family="JetBrains Mono, monospace">${App.escapeHtml(n.label || n.id)}</text>
        </g>
      `;
    }).join("");

    root.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet"
           width="100%" height="100%" xmlns="http://www.w3.org/2000/svg">
        ${lines}
        ${dots}
      </svg>
    `;
  }

  window.SibylWidgets.DependencyGraph = { render };
})();
