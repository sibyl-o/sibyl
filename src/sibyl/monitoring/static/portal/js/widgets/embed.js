/* GrafanaEmbed — render an iframe to a Grafana solo panel,
 * or a placeholder if SIBYL_GRAFANA_PUBLIC_URL isn't set.
 *
 * Usage: SibylWidgets.GrafanaEmbed.render(rootEl, { url, title, height });
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  /* Iframes + same-origin links can't set Authorization or X-API-Key
   * headers — only cookies and query params. The portal proxies Grafana
   * under /grafana/* and accepts ?api_key= as a fallback (matches the
   * WebSocket pattern). withAuth() appends the operator's localStorage
   * key so the iframe authenticates the same as fetch() calls. Same
   * origin, so the key never leaves Cloudflare's TLS terminator. */
  function withAuth(url) {
    if (!url) return url;
    const key = localStorage.getItem("sibyl-api-key") || "";
    if (!key) return url;
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}api_key=${encodeURIComponent(key)}`;
  }

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const title = opts.title || "Grafana panel";
    // Default 320 (was 240) — Grafana panels with a legend table need
    // ~80-120px below the chart for the legend rows, which 240 didn't
    // give. Audit 2026-05-01: 'PER-STRATEGY STACKED PNL' was rendering
    // with the legend cut off (chart filled iframe; second legend row
    // hidden under the iframe edge).
    const height = opts.height || 320;
    root.classList.add("widget");
    if (opts.url) {
      const authedUrl = withAuth(opts.url);
      root.innerHTML = `
        <div class="widget-header">
          <span class="title">${title}</span>
          <span class="actions">
            <a href="${authedUrl}" target="_blank" rel="noopener">↗</a>
          </span>
        </div>
        <div class="widget-body no-pad">
          <iframe class="embed-frame" src="${authedUrl}" style="height:${height}px" loading="lazy" referrerpolicy="no-referrer"></iframe>
        </div>
      `;
    } else {
      root.innerHTML = `
        <div class="widget-header"><span class="title">${title}</span></div>
        <div class="widget-body no-pad">
          <div class="embed-empty" style="height:${height}px">
            <div>
              Grafana embed not configured.
              <div class="hint">Set SIBYL_GRAFANA_PUBLIC_URL on the dashboard process to render this panel.</div>
            </div>
          </div>
        </div>
      `;
    }
  }

  window.SibylWidgets.GrafanaEmbed = { render };
})();
