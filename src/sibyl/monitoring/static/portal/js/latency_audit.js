/* Sibyl Ops Portal — sub-100ms render-latency audit.
 *
 * Wraps fetch() so every API call carries a perf timing pair, and
 * tracks per-widget render times through a tiny rolling-window
 * estimator. Aggregate stats are POSTed to /api/portal/latency-stats
 * once a minute (and on visibilitychange/beforeunload) where they
 * land in the sibyl_widget_render_seconds Prometheus histogram and
 * an append-only data/llm_reports/latency_<date>.jsonl log.
 *
 * Operator-visible signal: any widget whose rolling p50 exceeds the
 * 100 ms target gets its title bar flashed amber for 5 seconds.
 */
(function () {
  "use strict";

  const App = window.SibylPortal;
  if (!App) return;

  const TARGET_MS = 100;       // p50 budget
  const WINDOW_SIZE = 50;      // rolling samples per widget
  const FLUSH_MS = 60_000;     // periodic POST cadence

  const Audit = {
    state: {
      // widget_id -> { samples: [ms], last_render_ms, p50, last_flush_at }
      stats: {},
      pendingFlash: {},   // widget_id -> setTimeout id
      lastFlushAt: 0,
    },

    /* ─────── Public observation API ─────── */
    record(widgetId, renderMs) {
      if (!widgetId || renderMs == null || isNaN(renderMs)) return;
      const s = this.state.stats[widgetId] || { samples: [], last_render_ms: 0, p50: 0 };
      s.samples.push(renderMs);
      if (s.samples.length > WINDOW_SIZE) s.samples.shift();
      s.last_render_ms = renderMs;
      s.p50 = this.percentile(s.samples, 50);
      this.state.stats[widgetId] = s;
      // If p50 exceeds the budget, flash the title bar amber.
      if (s.p50 > TARGET_MS) {
        this.flashTitle(widgetId);
      }
    },

    percentile(arr, p) {
      if (!arr || !arr.length) return 0;
      const sorted = arr.slice().sort((a, b) => a - b);
      const idx = Math.floor(sorted.length * (p / 100));
      return sorted[Math.min(idx, sorted.length - 1)];
    },

    /* ─────── Title-bar amber flash ─────── */
    flashTitle(widgetId) {
      // Coalesce — don't queue overlapping flashes for the same widget
      if (this.state.pendingFlash[widgetId]) return;
      const widgets = document.querySelectorAll(`.widget[data-widget-id="${widgetId}"] .widget-header, .widget[data-widget-id="${widgetId}"]`);
      widgets.forEach(el => el.classList.add("latency-warn"));
      this.state.pendingFlash[widgetId] = setTimeout(() => {
        widgets.forEach(el => el.classList.remove("latency-warn"));
        delete this.state.pendingFlash[widgetId];
      }, 5000);
    },

    /* ─────── POST to /api/portal/latency-stats ─────── */
    /* `opts.unload` marks a page-teardown flush (beforeunload / tab-hidden).
     * Those use navigator.sendBeacon — the purpose-built, abort-proof,
     * fire-and-forget unload API — so a navigating page can't reject the
     * request and spew "latency flush failed: Failed to fetch" on every page
     * load. sendBeacon can't carry our ANALYST bearer header, so on an
     * auth-enabled deployment those last-gasp observations may be rejected;
     * that's acceptable — the 60s periodic flush below is the authenticated
     * primary data path. */
    async flush(opts) {
      opts = opts || {};
      const observations = [];
      for (const [widget_id, s] of Object.entries(this.state.stats)) {
        if (!s.samples.length) continue;
        observations.push({
          widget_id,
          render_ms: s.last_render_ms,
          p50_render_ms: s.p50,
          samples: s.samples.length,
          page: App.state.page,
          ts: new Date().toISOString(),
        });
      }
      if (!observations.length) return;
      const payload = JSON.stringify({ observations });

      if (opts.unload && typeof navigator !== "undefined" && navigator.sendBeacon) {
        try {
          navigator.sendBeacon(
            "/api/portal/latency-stats",
            new Blob([payload], { type: "application/json" }),
          );
          this.state.lastFlushAt = Date.now();
        } catch (_) { /* sendBeacon does not normally throw — ignore */ }
        return;
      }

      try {
        await fetch("/api/portal/latency-stats", {
          method: "POST",
          headers: App.apiHeaders(),
          body: payload,
          // keepalive lets the periodic flush complete even if it overlaps unload
          keepalive: true,
        });
        this.state.lastFlushAt = Date.now();
      } catch (err) {
        // Benign transients (navigation abort, brief offline) must not spam the
        // console — only genuinely unexpected errors get a dev-mode debug line.
        const benign = err && (err.name === "AbortError"
          || /Failed to fetch|NetworkError|load failed/i.test(err.message || ""));
        if (!benign) console.debug("latency flush failed:", err);
      }
    },

    /* ─────── Wrap fetch so every API request is timed end-to-end ─────── */
    wrapFetch() {
      const realFetch = window.fetch.bind(window);
      window.fetch = (input, init) => {
        const url = typeof input === "string"
          ? input
          : (input && input.url) || "";
        const t0 = performance.now();
        const widgetId = this.guessWidgetForUrl(url);
        const promise = realFetch(input, init);
        promise.then(
          () => {
            const dt = performance.now() - t0;
            if (widgetId) this.record(widgetId, dt);
          },
          () => {
            // Network errors still timed — useful for diagnosing 503 storms.
            const dt = performance.now() - t0;
            if (widgetId) this.record(widgetId, dt);
          },
        );
        return promise;
      };
    },

    /** Best-effort widget attribution from URL paths. */
    guessWidgetForUrl(url) {
      if (!url) return null;
      // Skip our own latency endpoint (avoid recursion)
      if (url.includes("/api/portal/latency-stats")) return null;
      // Map typical endpoints to widget ids
      const patterns = [
        [/\/api\/trading/, "topbar"],
        [/\/api\/strategies/, "topbar"],
        [/\/api\/portal\/recommendations/, "live-recs"],
        [/\/api\/portal\/risk-gates/, "live-risk-gates"],
        [/\/api\/portal\/grafana-embeds/, "grafana-embeds"],
        [/\/api\/portal\/workspaces/, "workspaces"],
        [/\/api\/data-freshness/, "live-heartbeats"],
        [/\/api\/audit-trail/, "audit-trail"],
        [/\/api\/llm\/ask/, "chatops-ask"],
        [/\/api\/models/, "models-table"],
        [/\/pages\/(\w+)/, m => `page-${m[1]}`],
      ];
      for (const [re, mapper] of patterns) {
        const m = url.match(re);
        if (m) return typeof mapper === "function" ? mapper(m) : mapper;
      }
      return null;
    },

    /* ─────── Bootstrap ─────── */
    init() {
      this.wrapFetch();
      // Periodic flush — authenticated keepalive fetch (primary data path)
      setInterval(() => this.flush(), FLUSH_MS);
      // Teardown flushes use sendBeacon (abort-proof, no console noise)
      window.addEventListener("beforeunload", () => this.flush({ unload: true }));
      document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "hidden") this.flush({ unload: true });
      });
    },
  };

  window.SibylLatencyAudit = Audit;

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", () => Audit.init());
  } else {
    setTimeout(() => Audit.init(), 0);
  }
})();
