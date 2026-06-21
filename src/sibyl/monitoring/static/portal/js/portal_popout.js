/* Sibyl Ops Portal — multi-monitor pop-out windows.
 *
 * Adds a "↗" button to every widget title bar; clicking opens
 *   /portal/widget/<widget-id>?detached=1
 * in a fresh browser window (640x480 default). The new window
 * remembers its last-known position/size in localStorage so the
 * operator's monitor 2/3 layout is sticky across reloads.
 *
 * The detached document loads the same static bundle the main
 * portal does (see _detached_widget_shell in portal_routes.py),
 * so widget JS, the WebSocket /ws/live, and /api/* readers all
 * keep working without any extra plumbing.
 */
(function () {
  "use strict";

  const App = window.SibylPortal;

  const LS_PREFIX = "sibyl-detach-pos:"; // + widget_id  → {top,left,w,h}

  const Popout = {
    /** Map of widget_id → window handle (so we don't open twice). */
    windows: {},

    init() {
      // Decorate widgets initially mounted in the DOM
      this.decorateAllWidgets(document);

      // After every page navigation, decorate freshly-mounted widgets.
      // We hook into App.bootPage by wrapping it (idempotent).
      if (App && typeof App.bootPage === "function" && !App.__popoutWrapped) {
        const orig = App.bootPage.bind(App);
        App.bootPage = (page) => {
          orig(page);
          // Wait one tick so per-page boot finishes appending to DOM.
          setTimeout(() => this.decorateAllWidgets(document), 0);
        };
        App.__popoutWrapped = true;
      }

      // If we're rendered inside a detached window, decorate the
      // mount point + register the close-tracker.
      if (this.isDetached()) {
        this.bootDetached();
      }

      // Registry for the workspace persistence layer
      App.state.detachedWidgets = App.state.detachedWidgets || {};
    },

    isDetached() {
      try {
        const u = new URL(window.location.href);
        return u.searchParams.get("detached") === "1" ||
               u.pathname.startsWith("/portal/widget/");
      } catch (_) {
        return false;
      }
    },

    /* ─────── Decoration: add the ↗ button to every widget header ─────── */
    decorateAllWidgets(root) {
      const headers = root.querySelectorAll(".widget .widget-header");
      headers.forEach(h => this.decorateHeader(h));
    },

    decorateHeader(header) {
      if (!header || header.dataset.popoutDecorated === "1") return;
      header.dataset.popoutDecorated = "1";
      const widget = header.closest(".widget");
      if (!widget) return;
      // Compute / assign widget id
      let wid = widget.dataset.widgetId;
      if (!wid) {
        const titleEl = header.querySelector(".title");
        const title = (titleEl && titleEl.textContent || "widget")
          .trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").slice(0, 40);
        wid = title || "widget";
        widget.dataset.widgetId = wid;
      }
      // Avoid duplicate buttons
      if (header.querySelector(".widget-detach-btn")) return;
      const btn = document.createElement("button");
      btn.className = "widget-detach-btn";
      btn.title = "Pop out into a new window";
      btn.setAttribute("aria-label", "detach widget");
      btn.textContent = "↗";
      btn.addEventListener("click", e => {
        e.preventDefault();
        e.stopPropagation();
        this.open(wid);
      });
      header.appendChild(btn);
    },

    /* ─────── Open a detached window ─────── */
    open(widgetId, opts) {
      opts = opts || {};
      const url = `/portal/widget/${encodeURIComponent(widgetId)}?detached=1`;
      const stored = this.loadPos(widgetId);
      const top = (opts.top !== undefined ? opts.top : (stored && stored.top)) || 80;
      const left = (opts.left !== undefined ? opts.left : (stored && stored.left)) || 80;
      const width = opts.width || (stored && stored.width) || 640;
      const height = opts.height || (stored && stored.height) || 480;
      const features = [
        `width=${width}`,
        `height=${height}`,
        `top=${top}`,
        `left=${left}`,
        "menubar=no",
        "toolbar=no",
        "location=no",
        "status=no",
      ].join(",");
      // If we already have a non-closed handle, just focus it.
      const prior = this.windows[widgetId];
      if (prior && !prior.closed) {
        try { prior.focus(); } catch (_) {}
        return prior;
      }
      const win = window.open(url, `sibyl-${widgetId}`, features);
      if (!win) {
        alert("Pop-up blocked. Allow pop-ups for the Sibyl portal to detach widgets.");
        return null;
      }
      this.windows[widgetId] = win;
      App.state.detachedWidgets[widgetId] = { url, top, left, width, height };

      // Restore size on next open: track moves/resizes on a rough
      // 2s interval. We can't add 'move' listeners cross-origin, so
      // we poll size on focus + close.
      const tick = () => {
        if (!win || win.closed) return;
        try {
          this.savePos(widgetId, {
            top: win.screenY ?? win.screenTop ?? top,
            left: win.screenX ?? win.screenLeft ?? left,
            width: win.outerWidth ?? width,
            height: win.outerHeight ?? height,
          });
        } catch (_) {
          // cross-origin guard — silently ignore
        }
      };
      const handle = setInterval(tick, 2000);
      // Track close: prune from registry
      const closer = setInterval(() => {
        if (win.closed) {
          clearInterval(handle);
          clearInterval(closer);
          delete this.windows[widgetId];
          delete App.state.detachedWidgets[widgetId];
        }
      }, 1500);
      return win;
    },

    /* ─────── Detached-mode bootstrap ─────── */
    bootDetached() {
      // Add a body class so popout.css styling kicks in
      document.body.classList.add("portal-detached-mode");
      // Resize the window from saved position on load. Browsers may
      // refuse moveTo/resizeTo if the window wasn't opened by JS, so
      // wrap in try/catch.
      const mount = document.getElementById("detached-mount");
      const wid = (mount && mount.dataset.widgetId) || this.widgetIdFromPath();
      if (wid) {
        const stored = this.loadPos(wid);
        if (stored && (stored.width || stored.height)) {
          try {
            window.resizeTo(stored.width || 640, stored.height || 480);
            window.moveTo(stored.left || 80, stored.top || 80);
          } catch (_) {}
        }
        this.renderDetachedWidget(wid, mount);
      }
      // Save geometry on resize / before unload
      window.addEventListener("beforeunload", () => {
        if (!wid) return;
        try {
          this.savePos(wid, {
            top: window.screenY ?? window.screenTop,
            left: window.screenX ?? window.screenLeft,
            width: window.outerWidth,
            height: window.outerHeight,
          });
        } catch (_) {}
      });
    },

    widgetIdFromPath() {
      try {
        const m = window.location.pathname.match(/^\/portal\/widget\/([^/]+)/);
        return m ? decodeURIComponent(m[1]) : null;
      } catch (_) {
        return null;
      }
    },

    /* ─────── Render the requested widget into the detached mount ─────── */
    renderDetachedWidget(widgetId, mount) {
      if (!mount) return;
      mount.innerHTML = `
        <div class="widget detached-widget" data-widget-id="${App.escapeHtml(widgetId)}">
          <div class="widget-header">
            <span class="title">${App.escapeHtml(widgetId)}</span>
            <span class="detached-tag">[detached]</span>
          </div>
          <div class="widget-body" id="detached-widget-body">
            <div class="page-section">Routing…</div>
          </div>
        </div>
      `;
      const body = document.getElementById("detached-widget-body");
      // Best-effort dispatch to a known widget renderer.
      const W = window.SibylWidgets || {};
      try {
        if (widgetId.startsWith("live-tape") || widgetId === "live-feed") {
          W.LiveFeed && W.LiveFeed.mount(body, { maxItems: 50 });
          return;
        }
        if (widgetId === "live-recs" || widgetId === "operator-review-queue") {
          this.bootRecsPanel(body);
          return;
        }
        if (widgetId === "live-risk-gates" || widgetId === "risk-gates") {
          this.bootRiskGatesPanel(body);
          return;
        }
        // Generic Grafana panel passthrough
        if (widgetId.startsWith("emb-")) {
          this.bootGrafanaEmbed(body, widgetId);
          return;
        }
      } catch (e) {
        console.warn("detached widget render failed:", e);
      }
      body.innerHTML = `
        <div class="page-section">
          Generic widget view for <code>${App.escapeHtml(widgetId)}</code>.
          <br><br>
          <a href="/" target="_top">Back to portal →</a>
        </div>
      `;
    },

    async bootRecsPanel(body) {
      const W = window.SibylWidgets || {};
      try {
        const data = await App.fetchJSON("/api/portal/recommendations?status=pending&limit=50");
        const recs = data.recommendations || [];
        if (!W.DenseTable) { body.textContent = JSON.stringify(recs); return; }
        W.DenseTable.render(body, {
          rows: recs,
          pageSize: 25,
          columns: [
            { key: "request_id", label: "ID", render: r => `<span class="muted">${App.escapeHtml((r.request_id||"").slice(-8))}</span>` },
            { key: "strategy", label: "Strategy" },
            { key: "ticker", label: "Ticker" },
            { key: "side", label: "Side" },
            { key: "qty", label: "Qty", num: true },
            { key: "est_price", label: "Est$", num: true, render: r => "$" + (r.est_price || 0).toFixed(2) },
            { key: "confidence", label: "Conf", num: true, render: r => ((r.confidence||0)*100).toFixed(0) + "%" },
          ],
        });
      } catch (err) {
        body.innerHTML = `<div class="page-error">${App.escapeHtml(String(err))}</div>`;
      }
    },

    async bootRiskGatesPanel(body) {
      try {
        const data = await App.fetchJSON("/api/portal/risk-gates");
        body.innerHTML = (data.layers || []).map(l => {
          const cls = l.last_trip_ts && l.trips_recent > 0 ? "tripped" : "healthy";
          // A11Y-STATTILE-04: role="group" + aria-label on pop-out gate tiles.
          return `<div class="gate ${cls}" role="group" aria-label="${App.escapeHtml(l.name)}"><div class="gate-name">${App.escapeHtml(l.name)}</div><div class="gate-state">${l.trips_recent>0?"TRIPPED":"OK"}</div></div>`;
        }).join("");
      } catch (err) {
        body.innerHTML = `<div class="page-error">${App.escapeHtml(String(err))}</div>`;
      }
    },

    async bootGrafanaEmbed(body, widgetId) {
      const W = window.SibylWidgets || {};
      try {
        const data = await App.fetchJSON("/api/portal/grafana-embeds");
        // widgetId == "emb-<slug>"
        const slug = widgetId.replace(/^emb-/, "");
        for (const group of Object.values(data.panels || {})) {
          for (const item of group) {
            if (item.id && (item.id === slug || item.id.endsWith("-" + slug))) {
              if (W.GrafanaEmbed) {
                W.GrafanaEmbed.render(body, { url: item.url, title: item.title, height: 380 });
              } else {
                // Reject non-http(s) URLs (rejects ``javascript:`` schemes the
                // /grafana-embeds endpoint should never return but we don't
                // trust attribute-context interpolation either — defense in
                // depth per audit 2026-05-22 Tier 3).
                const safeUrl = /^https?:\/\//i.test(item.url || "")
                  ? item.url
                  : "about:blank";
                body.innerHTML = `<iframe src="${App.escapeHtml(safeUrl)}" style="width:100%;height:380px;border:0"></iframe>`;
              }
              return;
            }
          }
        }
        body.innerHTML = `<div class="page-error">unknown grafana embed: ${App.escapeHtml(slug)}</div>`;
      } catch (err) {
        body.innerHTML = `<div class="page-error">${App.escapeHtml(String(err))}</div>`;
      }
    },

    /* ─────── Position persistence ─────── */
    loadPos(widgetId) {
      try {
        const raw = localStorage.getItem(LS_PREFIX + widgetId);
        return raw ? JSON.parse(raw) : null;
      } catch (_) {
        return null;
      }
    },
    savePos(widgetId, pos) {
      try {
        localStorage.setItem(LS_PREFIX + widgetId, JSON.stringify(pos));
      } catch (_) {}
    },
  };

  window.SibylPopout = Popout;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => Popout.init());
  } else {
    setTimeout(() => Popout.init(), 0);
  }
})();
