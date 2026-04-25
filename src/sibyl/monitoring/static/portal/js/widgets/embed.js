/* GrafanaEmbed — render an iframe to a Grafana solo panel,
 * or a placeholder if SIBYL_GRAFANA_PUBLIC_URL isn't set.
 *
 * Usage: SibylWidgets.GrafanaEmbed.render(rootEl, { url, title, height });
 */
(function () {
  "use strict";
  window.SibylWidgets = window.SibylWidgets || {};

  function render(root, opts) {
    if (!root) return;
    opts = opts || {};
    const title = opts.title || "Grafana panel";
    const height = opts.height || 240;
    root.classList.add("widget");
    if (opts.url) {
      root.innerHTML = `
        <div class="widget-header">
          <span class="title">${title}</span>
          <span class="actions">
            <a href="${opts.url}" target="_blank" rel="noopener">↗</a>
          </span>
        </div>
        <div class="widget-body no-pad">
          <iframe class="embed-frame" src="${opts.url}" style="height:${height}px" loading="lazy" referrerpolicy="no-referrer"></iframe>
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
