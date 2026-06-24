/* Sibyl Ops Portal — Bloomberg-style Command Palette (⌘K / Ctrl+K).
 *
 * Function-code grammar:
 *   - Plain typing fuzzy-matches across pages, strategies, models, fills, alerts.
 *   - Bloomberg-grammar shortcuts (case-insensitive, leading verb):
 *       LIVE                       → jump to Live page
 *       STRATEGIES <ticker>        → Strategies page filtered to <ticker>
 *       HALT <strategy>            → confirmation prompt + POST /api/portal/halt-strategy
 *       APPROVE <rec_id>           → POST /api/portal/approve-rec
 *       GO <page>                  → navigate to page
 *       ASK <question>             → POST /api/llm/ask (results show inline)
 *
 * Entries are indexed on first open() and refreshed on each subsequent open()
 * that is more than REFRESH_TTL_MS (5 min) after the last refresh. No
 * background polling — the palette is operator-triggered, so on-open freshness
 * is sufficient and avoids ~5,760 req/day of closed-palette waste.
 *
 * Fuzzy matching uses Fuse.js, lazy-loaded on the first open() call.
 * CSP note: fuse.min.js is served from the same origin (/static/…); a
 * dynamically-injected <script src="…"> covered by CSP 'self' does NOT
 * need a nonce (nonces are only required for inline scripts). The
 * existing substring fallback in filter() keeps search fully usable
 * from first keystroke while Fuse loads, and permanently if it fails.
 */
(function () {
  "use strict";

  if (!window.SibylPortal) {
    console.warn("command_palette.js: SibylPortal shell not loaded");
    return;
  }
  const App = window.SibylPortal;

  // NAV-04: derive from App.PAGES (which portal.js populates from the DOM's
  // .nav-link[data-page] attrs — same source as the router).  This ensures all
  // 21 pages are reachable via ⌘K and the GO verb, and stays in sync with
  // index.html automatically.  Fall back to ["live"] only if portal.js hasn't
  // run yet (shouldn't happen since portal.js is non-deferred and loads first).
  const PAGES = (App.PAGES && App.PAGES.length) ? App.PAGES : ["live"];

  // On-open refresh: skip refetch if the index was built less than this many
  // milliseconds ago. Balances freshness vs. request volume.
  const REFRESH_TTL_MS = 5 * 60 * 1000; // 5 minutes

  // Bloomberg-style verbs. Lower-case keys; values are handlers that take
  // (args:string, palette:Palette).
  const VERBS = {
    "live": (_args, p) => { p.close(); App.navigate("live"); },
    "strategies": (args, p) => {
      p.close();
      const filter = (args || "").trim();
      App.navigate("strategies");
      if (filter) {
        // After fragment loads, try to push the filter into a search input.
        setTimeout(() => {
          const inp = document.querySelector("#page-root input[type=text], #page-root input[type=search]");
          if (inp) { inp.value = filter; inp.dispatchEvent(new Event("input", { bubbles: true })); }
        }, 200);
      }
    },
    "risk":      (_a, p) => { p.close(); App.navigate("risk"); },
    "models":    (_a, p) => { p.close(); App.navigate("models"); },
    "markets":   (_a, p) => { p.close(); App.navigate("markets"); },
    "audit":     (_a, p) => { p.close(); App.navigate("audit"); },
    "chatops":   (_a, p) => { p.close(); App.navigate("chatops"); },
    "synthesis": (_a, p) => { p.close(); App.navigate("synthesis"); },
    "settings":  (_a, p) => { p.close(); App.navigate("settings"); },
    "go": (args, p) => {
      const target = (args || "").trim().toLowerCase();
      if (PAGES.includes(target)) { p.close(); App.navigate(target); }
    },
    "halt": async (args, p) => {
      const strat = (args || "").trim();
      if (!strat) return;
      const ok = window.confirm(`HALT strategy "${strat}"? This stops new orders until cleared.`);
      if (!ok) return;
      try {
        await App.fetchJSON("/api/portal/halt-strategy", {
          method: "POST",
          body: JSON.stringify({ strategy: strat, reason: "halt_via_cmdk" }),
        });
        p.flash(`HALTED ${strat}`);
      } catch (err) {
        p.flash(`halt failed: ${err.message || err}`, true);
      }
      p.close();
    },
    "approve": async (args, p) => {
      const rid = (args || "").trim();
      if (!rid) return;
      try {
        await App.fetchJSON("/api/portal/approve-rec", {
          method: "POST",
          body: JSON.stringify({ request_id: rid, action: "approve" }),
        });
        p.flash(`APPROVED ${rid}`);
      } catch (err) {
        p.flash(`approve failed: ${err.message || err}`, true);
      }
      p.close();
    },
    "ask": async (args, p) => {
      const q = (args || "").trim();
      if (!q) return;
      p.flash("asking…");
      try {
        const ans = await App.fetchJSON("/api/llm/ask", {
          method: "POST",
          body: JSON.stringify({ question: q }),
        });
        p.showAnswer(ans.text || "(no answer)");
      } catch (err) {
        p.flash(`ask failed: ${err.message || err}`, true);
      }
    },
  };

  /* ─────── Index builder ─────── */

  async function buildIndex() {
    const entries = [];

    for (const p of PAGES) {
      entries.push({
        type: "page",
        label: p.charAt(0).toUpperCase() + p.slice(1),
        hint: "Page",
        verb: p.toUpperCase(),
        action: (palette) => { palette.close(); App.navigate(p); },
      });
    }

    // Strategies
    try {
      const s = await App.fetchJSON("/api/strategies");
      for (const st of (s.strategies || []).slice(0, 100)) {
        const halted = st.halted ? " · HALTED" : "";
        entries.push({
          type: "strategy",
          label: st.strategy,
          hint: `Strategy${halted}`,
          verb: `HALT ${st.strategy}`,
          action: (palette) => { palette.close(); App.navigate("strategies"); },
        });
      }
    } catch (_) {}

    // Models
    try {
      const m = await App.fetchJSON("/api/models");
      if (Array.isArray(m)) {
        for (const md of m.slice(0, 200)) {
          entries.push({
            type: "model",
            label: md.model_id,
            hint: `Model · ${md.status || "?"}`,
            verb: `MODELS`,
            action: (palette) => { palette.close(); App.navigate("models"); },
          });
        }
      }
    } catch (_) {}

    // Recent fills
    try {
      const trades = await App.fetchJSON("/api/trades?limit=20");
      if (Array.isArray(trades)) {
        for (const t of trades.slice(0, 20)) {
          const cid = t.contract_id || t.ticker || "?";
          const side = (t.side || "").toUpperCase();
          const price = t.price_cents != null ? `${t.price_cents}¢` : "";
          entries.push({
            type: "fill",
            label: `${side} ${cid} ${price}`.trim(),
            hint: `Fill · ${t.strategy || ""}`,
            verb: "AUDIT",
            action: (palette) => { palette.close(); App.navigate("audit"); },
          });
        }
      }
    } catch (_) {}

    // Recent SEC alerts
    try {
      const a = await App.fetchJSON("/api/audit-trail?event_type=sec_alert&limit=10");
      for (const evt of (a.events || []).slice(0, 10)) {
        entries.push({
          type: "alert",
          label: evt.contract_id || evt.ticker || evt.reason || "alert",
          hint: `SEC alert · ${evt.timestamp || ""}`.slice(0, 60),
          verb: "AUDIT",
          action: (palette) => { palette.close(); App.navigate("audit"); },
        });
      }
    } catch (_) {}

    // Quick actions (templated, fill in via verb input)
    entries.push({
      type: "action", label: "Halt strategy…", hint: "Type: HALT <strategy>",
      verb: "HALT", action: (p) => { p.input.value = "HALT "; p.input.focus(); },
    });
    entries.push({
      type: "action", label: "Approve recommendation…", hint: "Type: APPROVE <rec_id>",
      verb: "APPROVE", action: (p) => { p.input.value = "APPROVE "; p.input.focus(); },
    });
    entries.push({
      type: "action", label: "Ask Sibyl…", hint: "Type: ASK <question>",
      verb: "ASK", action: (p) => { p.input.value = "ASK "; p.input.focus(); },
    });

    return entries;
  }

  /* ─────── Palette controller ─────── */

  class Palette {
    constructor() {
      this.entries = [];
      this.fuse = null;
      this.focusedIdx = 0;
      // Timestamp (ms) of the most recent successful buildIndex() call.
      // Used by open() to skip redundant fetches within REFRESH_TTL_MS.
      this.lastRefreshTs = 0;
      // Lazy-Fuse state: prevent concurrent/repeated injections.
      this._fuseLoading = false;
      this._fuseLoaded = false;
      this.injectDom();
      this.bindKeys();
      // No background setInterval — index is built on the first open() call
      // so that closed-palette overhead is zero.
    }

    injectDom() {
      // Reuse existing #cmdk if present (defined in index.html), otherwise create.
      let backdrop = document.getElementById("cmdk");
      const created = !backdrop;
      if (!backdrop) {
        backdrop = document.createElement("div");
        backdrop.id = "cmdk";
        backdrop.className = "cmdk-backdrop sibyl-cmdk-v2";
        backdrop.innerHTML = `
          <div class="cmdk sibyl-cmdk-modal" role="dialog" aria-modal="true">
            <input id="cmdk-input" type="text" autocomplete="off" spellcheck="false"
                   placeholder="Jump to page, strategy, model — or type LIVE / HALT / APPROVE / ASK…" />
            <div class="cmdk-status" id="cmdk-status"></div>
            <div class="cmdk-results sibyl-cmdk-results" id="cmdk-results" role="listbox"></div>
            <div class="cmdk-footer">
              <span><kbd>↑↓</kbd> navigate</span>
              <span><kbd>Enter</kbd> run</span>
              <span><kbd>Esc</kbd> close</span>
            </div>
          </div>
        `;
        document.body.appendChild(backdrop);
      } else {
        backdrop.classList.add("sibyl-cmdk-v2");
        // Augment legacy modal with footer + status if missing.
        const modal = backdrop.querySelector(".cmdk");
        if (modal && !modal.querySelector(".cmdk-footer")) {
          const status = document.createElement("div");
          status.className = "cmdk-status";
          status.id = "cmdk-status";
          modal.appendChild(status);
          const foot = document.createElement("div");
          foot.className = "cmdk-footer";
          foot.innerHTML = `<span><kbd>↑↓</kbd> navigate</span>
                            <span><kbd>Enter</kbd> run</span>
                            <span><kbd>Esc</kbd> close</span>`;
          modal.appendChild(foot);
        }
      }
      this.backdrop = backdrop;
      this.input = document.getElementById("cmdk-input");
      this.results = document.getElementById("cmdk-results");
      this.status = document.getElementById("cmdk-status");

      // Click-to-close on backdrop
      this.backdrop.addEventListener("click", (e) => {
        if (e.target === this.backdrop) this.close();
      });

      this.input.addEventListener("input", () => { this.focusedIdx = 0; this.render(); });
      this.input.addEventListener("keydown", (e) => this.onKey(e));
      // Re-bind trigger button (overrides legacy palette wiring).
      const trig = document.getElementById("cmdk-trigger");
      if (trig) {
        const fresh = trig.cloneNode(true);
        trig.parentNode.replaceChild(fresh, trig);
        fresh.addEventListener("click", () => this.open());
      }
      void created;
    }

    bindKeys() {
      // Global ⌘K / Ctrl+K. Capture-phase so we beat the legacy listener.
      document.addEventListener("keydown", (e) => {
        if ((e.metaKey || e.ctrlKey) && e.key && e.key.toLowerCase() === "k") {
          e.preventDefault();
          e.stopPropagation();
          this.toggle();
        } else if (e.key === "Escape" && this.isOpen()) {
          this.close();
        }
      }, true);
    }

    isOpen() { return this.backdrop.classList.contains("open"); }

    toggle() { this.isOpen() ? this.close() : this.open(); }

    open() {
      this.backdrop.classList.add("open");
      this.input.value = "";
      this.focusedIdx = 0;
      this.setStatus("");
      this.render();
      setTimeout(() => this.input.focus(), 10);

      // Refresh the index on open if the cache is stale (or this is the very
      // first open). Substring fallback keeps search usable while fetching.
      const now = Date.now();
      if (now - this.lastRefreshTs > REFRESH_TTL_MS) {
        this.refresh();
      }

      // Lazy-load Fuse on first open. Same-origin src script is permitted by
      // CSP 'self' without a nonce; nonces are only for inline scripts.
      // The substring fallback in filter() handles search until onload fires,
      // and permanently if Fuse fails to load.
      if (!this._fuseLoading && !this._fuseLoaded) {
        this._fuseLoading = true;
        const script = document.createElement("script");
        script.src = "/static/js/vendor/fuse.min.js";
        script.onload = () => {
          this._fuseLoaded = true;
          this._fuseLoading = false;
          this.rebuildFuse();
          if (this.isOpen()) this.render();
        };
        script.onerror = () => {
          this._fuseLoading = false;
          // Keep substring fallback; log at debug level only.
          console.debug("cmdk: fuse.min.js failed to load — using substring fallback");
        };
        document.head.appendChild(script);
      }
    }

    close() {
      this.backdrop.classList.remove("open");
      this.setStatus("");
    }

    setStatus(msg, isError) {
      if (!this.status) return;
      this.status.textContent = msg || "";
      this.status.classList.toggle("error", !!isError);
      this.status.classList.toggle("active", !!msg);
    }

    flash(msg, isError) {
      this.setStatus(msg, isError);
      setTimeout(() => this.setStatus(""), 2500);
    }

    showAnswer(text) {
      // Render an LLM answer inline above the result list.
      this.results.innerHTML = `<div class="cmdk-answer">${App.escapeHtml(text)}</div>`;
    }

    async refresh() {
      try {
        this.entries = await buildIndex();
        this.lastRefreshTs = Date.now();
        this.rebuildFuse();
        if (this.isOpen()) this.render();
      } catch (err) {
        console.warn("cmdk index refresh failed:", err);
      }
    }

    rebuildFuse() {
      if (typeof window.Fuse !== "function") { this.fuse = null; return; }
      this.fuse = new window.Fuse(this.entries, {
        keys: ["label", "hint", "type", "verb"],
        threshold: 0.4,
        ignoreLocation: true,
        minMatchCharLength: 1,
      });
    }

    /* Parse the verb at the front of input. Returns
       { verb: "halt", args: "...", isVerb: true } or null. */
    parseVerb(q) {
      const trimmed = q.trim();
      if (!trimmed) return null;
      const space = trimmed.indexOf(" ");
      const head = (space < 0 ? trimmed : trimmed.slice(0, space)).toLowerCase();
      const args = space < 0 ? "" : trimmed.slice(space + 1);
      if (Object.prototype.hasOwnProperty.call(VERBS, head)) {
        return { verb: head, args, isVerb: true };
      }
      return null;
    }

    filter(q) {
      if (!q.trim()) return this.entries.slice(0, 40);
      if (this.fuse) {
        return this.fuse.search(q).slice(0, 40).map(h => h.item);
      }
      const lc = q.toLowerCase();
      return this.entries.filter(e =>
        (e.label + " " + e.hint + " " + e.verb).toLowerCase().includes(lc)
      ).slice(0, 40);
    }

    render() {
      const q = this.input.value;
      const parsedVerb = this.parseVerb(q);
      let html = "";
      if (parsedVerb) {
        html += `<div class="cmdk-verb">VERB: <strong>${parsedVerb.verb.toUpperCase()}</strong>`
              + (parsedVerb.args ? ` <span class="cmdk-args">${App.escapeHtml(parsedVerb.args)}</span>` : "")
              + ` — press <kbd>Enter</kbd> to run</div>`;
      }
      const items = this.filter(q);
      if (!items.length && !parsedVerb) {
        // NAV-07: verb hint so operators discover the Bloomberg-grammar shortcuts.
        html += `<div class="cmdk-empty">No matches — try: <kbd>GO</kbd> &lt;page&gt;, <kbd>HALT</kbd>, <kbd>APPROVE</kbd>, <kbd>ASK</kbd></div>`;
      } else {
        html += items.map((e, i) => `
          <div class="cmdk-result sibyl-cmdk-row ${i === this.focusedIdx ? 'focused' : ''}"
               data-i="${i}" role="option">
            <span class="cmdk-type cmdk-type-${e.type}">${e.type}</span>
            <span class="cmdk-label">${App.escapeHtml(e.label)}</span>
            <span class="cmdk-hint">${App.escapeHtml(e.hint || "")}</span>
          </div>
        `).join("");
      }
      this.results.innerHTML = html;
      this.results.querySelectorAll(".cmdk-result").forEach(el => {
        el.addEventListener("click", () => {
          const i = parseInt(el.dataset.i, 10);
          const target = items[i];
          if (target) target.action(this);
        });
        el.addEventListener("mouseenter", () => {
          this.focusedIdx = parseInt(el.dataset.i, 10);
          this.results.querySelectorAll(".cmdk-result").forEach(r =>
            r.classList.toggle("focused", parseInt(r.dataset.i, 10) === this.focusedIdx));
        });
      });
    }

    onKey(e) {
      const items = this.filter(this.input.value);
      const verb = this.parseVerb(this.input.value);
      if (e.key === "Escape") { this.close(); return; }
      if (e.key === "ArrowDown") {
        this.focusedIdx = Math.min(this.focusedIdx + 1, Math.max(items.length - 1, 0));
        this.render(); e.preventDefault(); return;
      }
      if (e.key === "ArrowUp") {
        this.focusedIdx = Math.max(this.focusedIdx - 1, 0);
        this.render(); e.preventDefault(); return;
      }
      if (e.key === "Enter") {
        if (verb) {
          const fn = VERBS[verb.verb];
          try { fn(verb.args, this); } catch (err) { this.flash(String(err), true); }
        } else if (items[this.focusedIdx]) {
          items[this.focusedIdx].action(this);
        }
        e.preventDefault();
      }
    }
  }

  /* ─────── Boot ─────── */

  function boot() {
    const palette = new Palette();
    App._cmdk = {
      open: () => palette.open(),
      close: () => palette.close(),
      toggle: () => palette.toggle(),
      refresh: () => palette.refresh(),
      // NAV-07: expose the VERBS key list so portal.js initShortcutsOverlay()
      // can derive the palette-verbs section from the live keymap, not a
      // hardcoded duplicate.  Upper-cased so the overlay renders them as verbs.
      _verbs: Object.keys(VERBS).map(v => v.toUpperCase()),
    };
    window.SibylCmdK = palette;
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
